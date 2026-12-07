// SPDX-License-Identifier: Unlicense
pragma solidity ^0.8.24;

import "../contracts/SiphonDelegate.sol";

interface Vm {
    function addr(uint256 key) external returns (address);
    function chainId(uint256 id) external;
    function deal(address account, uint256 balance) external;
    function etch(address target, bytes calldata code) external;
    function prank(address sender) external;
    function expectRevert(bytes4 selector) external;
    function readFile(string calldata path) external view returns (string memory);
    function parseJsonBytes(string calldata json, string calldata key) external pure returns (bytes memory);
}

contract MockRounds {
    function currentRound() external pure returns (uint256) { return 100; }
}

contract MockBonding {
    uint256 public storedStake;
    uint256 public storedFees;
    uint256 public lastClaim;
    uint256 public lastReward;
    address public lastRecipient;
    address public lastSender;
    address[4] public lastHints;

    function init() external {
        storedStake = 3 ether;
        storedFees = 0.1 ether;
        lastClaim = 99;
        lastReward = 99;
    }

    function getDelegator(address) external view returns (uint256, uint256, address, uint256, uint256, uint256, uint256) {
        return (storedStake, storedFees, address(0), 0, 0, lastClaim, 0);
    }

    function getTranscoder(address)
        external view returns (uint256, uint256, uint256, uint256, uint256, uint256, uint256, uint256, uint256, uint256)
    { return (lastReward, 0, 0, 0, 0, 0, 0, 0, 0, 0); }

    function pendingStake(address, uint256) external view returns (uint256) { return storedStake + 1 ether; }
    function pendingFees(address, uint256) external view returns (uint256) { return storedFees + 0.1 ether; }
    function isActiveTranscoder(address) external pure returns (bool) { return true; }
    function reward() external { lastReward = 100; }

    uint256 public rewardCut;
    function transcoder(uint256 rewardCut_, uint256) external { rewardCut = rewardCut_; }

    function claim() private {
        if (lastClaim < 100) {
            storedStake += 1 ether;
            storedFees += 0.1 ether;
            lastClaim = 100;
        }
    }

    function transferBond(address to, uint256 amount, address a, address b, address c, address d) external {
        claim();
        storedStake -= amount;
        lastRecipient = to;
        lastSender = msg.sender;
        lastHints = [a, b, c, d];
    }

    function withdrawFees(address payable to, uint256 amount) external {
        claim();
        storedFees -= amount;
        lastRecipient = to;
        lastSender = msg.sender;
        to.transfer(amount);
    }
}

contract MockToken {
    mapping(address => uint256) public balanceOf;
    function mint(address to, uint256 amount) external { balanceOf[to] += amount; }
    function transfer(address to, uint256 amount) external returns (bool) {
        balanceOf[msg.sender] -= amount;
        balanceOf[to] += amount;
        return true;
    }
}

contract LookalikePoll {
    function vote(uint256) external pure {}
}

contract SiphonDelegateTest {
    Vm private constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));
    address private constant BURNER = address(0xBEEF);
    address payable private constant RECEIVER = payable(address(0xCAFE));
    MockBonding private constant BONDING = MockBonding(0x35Bcf3c30594191d53231E4FF333E8A770453e40);
    address private constant ROUNDS = 0xdd6f56DcC28D3F5f27084381fE8Df634985cc39f;
    address private source;
    SiphonDelegate private delegate;
    SiphonDelegate private implementation;

    function setUp() external {
        vm.chainId(42161);
        source = vm.addr(1);
        vm.etch(address(BONDING), address(new MockBonding()).code);
        vm.etch(ROUNDS, address(new MockRounds()).code);
        BONDING.init();
        vm.deal(address(BONDING), 1 ether);
        vm.deal(source, 0.005 ether);
        implementation = deploy(abi.encode(source, BURNER, RECEIVER, RECEIVER, 1 ether, 0.01 ether, true, uint256(7)));
        vm.etch(source, abi.encodePacked(hex"ef0100", address(implementation)));
        delegate = SiphonDelegate(payable(source));
    }

    // Deploy the bundled artifact so the tests exercise the bytecode Siphon ships and verifies.
    function deploy(bytes memory args) private returns (SiphonDelegate deployed) {
        bytes memory initCode = bytes.concat(
            vm.parseJsonBytes(vm.readFile("contracts/SiphonDelegate.json"), ".bytecode"), args
        );
        assembly { deployed := create(0, add(initCode, 0x20), mload(initCode)) }
    }

    function delegateWith(uint256 permissions) private returns (SiphonDelegate) {
        SiphonDelegate restricted =
            deploy(abi.encode(source, BURNER, RECEIVER, RECEIVER, 1 ether, 0.01 ether, true, permissions));
        require(address(restricted) != address(0), "deployment failed");
        vm.etch(source, abi.encodePacked(hex"ef0100", address(restricted)));
        return SiphonDelegate(payable(source));
    }

    function testSendLptMovesWholeBalanceToReceiver() external {
        MockToken token = MockToken(0x289ba1701C2F088cf0faf8B3705246331cB8A839);
        vm.etch(address(token), address(new MockToken()).code);
        SiphonDelegate core = delegateWith(0);
        vm.prank(BURNER);
        vm.expectRevert(SiphonDelegate.InsufficientExcess.selector);
        core.sendLpt();
        token.mint(source, 5 ether);
        vm.prank(BURNER);
        core.sendLpt();
        require(token.balanceOf(source) == 0 && token.balanceOf(RECEIVER) == 5 ether, "LPT payout");
        vm.expectRevert(SiphonDelegate.Unauthorized.selector);
        core.sendLpt();
    }

    function testRejectsZeroFloorAndUnknownPermissions() external {
        require(address(deploy(abi.encode(source, BURNER, RECEIVER, RECEIVER, 0, 0.01 ether, true, uint256(7)))) == address(0),
            "zero floor accepted");
        require(address(deploy(abi.encode(source, BURNER, RECEIVER, RECEIVER, 1, 0.01 ether, true, uint256(8)))) == address(0),
            "unknown permission accepted");
        require(address(deploy(abi.encode(source, BURNER, RECEIVER, RECEIVER, 1, 0.01 ether, true, uint256(0)))) != address(0),
            "core-only delegate rejected");
    }

    function testDisabledFeaturesRevert() external {
        SiphonDelegate core = delegateWith(0);
        vm.prank(BURNER);
        vm.expectRevert(SiphonDelegate.FeatureDisabled.selector);
        core.transcoder(1, 1);
        vm.prank(BURNER);
        vm.expectRevert(SiphonDelegate.FeatureDisabled.selector);
        core.castVote(1, 1);
        vm.prank(BURNER);
        vm.expectRevert(SiphonDelegate.FeatureDisabled.selector);
        core.castVoteWithReason(1, 1, "");
        vm.prank(BURNER);
        vm.expectRevert(SiphonDelegate.FeatureDisabled.selector);
        core.voteOnPoll(address(1), 0);
        // Core actions keep working without optional features.
        vm.prank(BURNER);
        core.reward();
    }

    function testCommissionOnlyWhenAllowed() external {
        SiphonDelegate votesOnly = delegateWith(6);
        vm.prank(BURNER);
        vm.expectRevert(SiphonDelegate.FeatureDisabled.selector);
        votesOnly.transcoder(1, 1);
        SiphonDelegate commission = delegateWith(1);
        vm.prank(BURNER);
        commission.transcoder(123, 1);
        require(BONDING.rewardCut() == 123, "commission not set");
    }

    function testRejectsWrongCallerAndDirectImplementationCalls() external {
        vm.expectRevert(SiphonDelegate.Unauthorized.selector);
        delegate.reward();
        vm.prank(BURNER);
        vm.expectRevert(SiphonDelegate.WrongContext.selector);
        implementation.reward();
    }

    function testBondFloorUsesCurrentClaimableStakeAndPreservesHints() external {
        vm.prank(BURNER);
        vm.expectRevert(SiphonDelegate.RewardRequired.selector);
        delegate.transferBond(1 ether, address(0), address(0), address(0), address(0));
        vm.prank(BURNER);
        delegate.reward();
        vm.prank(BURNER);
        vm.expectRevert(SiphonDelegate.InsufficientExcess.selector);
        delegate.transferBond(3 ether + 1, address(0), address(0), address(0), address(0));
        vm.prank(BURNER);
        delegate.transferBond(3 ether, address(1), address(2), address(3), address(4));
        require(BONDING.lastSender() == source && BONDING.lastRecipient() == RECEIVER, "bond accounts");
        require(BONDING.storedStake() == 1 ether, "bond floor");
        for (uint256 i; i < 4; ++i) require(BONDING.lastHints(i) == address(uint160(i + 1)), "hint changed");
        vm.prank(BURNER);
        vm.expectRevert(SiphonDelegate.InsufficientExcess.selector);
        delegate.transferBond(1, address(0), address(0), address(0), address(0));
    }

    function testFeeRoutingReserveAndAlreadyClaimedFees() external {
        vm.prank(BURNER);
        vm.expectRevert(SiphonDelegate.RewardRequired.selector);
        delegate.withdrawFees(0.1 ether);
        vm.prank(BURNER);
        delegate.reward();
        vm.prank(BURNER);
        delegate.withdrawFees(0.1 ether);
        require(BONDING.lastRecipient() == source && source.balance == 0.105 ether, "source top-up");
        vm.prank(BURNER);
        vm.expectRevert(SiphonDelegate.InsufficientFees.selector);
        delegate.withdrawFees(0.1 ether + 1);
        vm.prank(BURNER);
        delegate.withdrawFees(0.1 ether);
        require(BONDING.lastRecipient() == RECEIVER && RECEIVER.balance == 0.1 ether, "fee destination");
        vm.prank(BURNER);
        delegate.sendEth();
        require(source.balance == 0.01 ether && RECEIVER.balance == 0.195 ether, "ETH reserve or payout");
    }

    function testPollRequiresKnownRuntimeBytecode() external {
        address lookalike = address(new LookalikePoll());
        vm.prank(BURNER);
        vm.expectRevert(SiphonDelegate.UnsupportedPoll.selector);
        delegate.voteOnPoll(lookalike, 1);
    }
}
