// SPDX-License-Identifier: Unlicense
pragma solidity ^0.8.24;

import "../contracts/SiphonDelegate.sol";

interface ForkVm {
    struct Log { bytes32[] topics; bytes data; address emitter; }
    function skip(bool) external;
    function deal(address account, uint256 balance) external;
    function etch(address target, bytes calldata code) external;
    function prank(address sender) external;
    function roll(uint256 height) external;
    function recordLogs() external;
    function getRecordedLogs() external returns (Log[] memory);
    function readFile(string calldata path) external view returns (string memory);
    function parseJsonBytes(string calldata json, string calldata key) external pure returns (bytes memory);
}

interface IForkGovernor {
    function hasVoted(uint256 proposal, address voter) external view returns (bool);
}

interface IForkPoll {
    function endBlock() external view returns (uint256);
}

contract SiphonDelegateForkTest {
    ForkVm private constant vm = ForkVm(address(uint160(uint256(keccak256("hevm cheat code")))));
    address private constant SOURCE = 0x847791cBF03be716A7fe9Dc8c9Affe17Bd49Ae5e;
    address private constant BURNER = address(0xBEEF);
    address payable private constant RECEIVER = payable(0x13c4299Cc484C9ee85c7315c18860d6C377c03bf);
    ISiphonBondingManager private constant BONDING = ISiphonBondingManager(0x35Bcf3c30594191d53231E4FF333E8A770453e40);
    IForkGovernor private constant GOVERNOR = IForkGovernor(0xcFE4E2879B786C3aa075813F0E364bb5acCb6aa0);
    address private constant POLL = address(bytes20(hex"0f7e33a3601a3e94a3d5bd245587fa6cf210071a"));

    function setUp() external {
        vm.skip(block.chainid != 42161);
    }

    function install(address source, uint256 ethReserve) private returns (SiphonDelegate) {
        bytes memory creation = vm.parseJsonBytes(vm.readFile("contracts/SiphonDelegate.json"), ".bytecode");
        bytes memory initCode = bytes.concat(creation, abi.encode(source, BURNER, RECEIVER, RECEIVER, 1 ether, ethReserve, true, uint256(7)));
        address implementation;
        assembly { implementation := create(0, add(initCode, 0x20), mload(initCode)) }
        require(implementation != address(0), "artifact deployment failed");
        vm.etch(source, abi.encodePacked(hex"ef0100", implementation));
        return SiphonDelegate(payable(source));
    }

    // Fork block 530959090, immediately before the orchestrator rewarded.
    function testPreRewardForkHinted() external {
        SiphonDelegate delegate = install(SOURCE, 0.01 ether);
        vm.prank(BURNER);
        delegate.rewardWithHint(
            address(bytes20(hex"ac2e50c8f7ac0f82923a7df9d9903f6ec4741919")),
            address(bytes20(hex"f5a88945ce64b5648b895e05eb1edf693dde8905"))
        );
        (uint256 rewardRound,,,,,,,,,) = BONDING.getTranscoder(SOURCE);
        require(rewardRound == 4431, "reward not attributed to source");
    }

    function testPreRewardForkUnhinted() external {
        SiphonDelegate delegate = install(SOURCE, 0.01 ether);
        vm.prank(BURNER);
        delegate.reward();
        (uint256 rewardRound,,,,,,,,,) = BONDING.getTranscoder(SOURCE);
        require(rewardRound == 4431, "reward not attributed to source");
    }

    // Fork block 531123440. The source is rewarded, the receiver has authorized it.
    function testOperatingForkBondAndCommission() external {
        SiphonDelegate delegate = install(SOURCE, 0.01 ether);
        uint256 excess = BONDING.pendingStake(SOURCE, 4431) - 1 ether;
        require(excess > 0, "fixture has no excess stake");
        vm.prank(BURNER);
        delegate.transferBond(excess, address(0), address(0), address(0), address(0));
        (uint256 bonded,,,,,,) = BONDING.getDelegator(SOURCE);
        require(bonded == 1 ether, "incorrect remaining bond");
        vm.prank(BURNER);
        delegate.transcoder(110001, 1000000);
        (, uint256 rewardCut,,,,,,,,) = BONDING.getTranscoder(SOURCE);
        require(rewardCut == 110001, "rates not updated for source");
    }

    function testOperatingForkWithdrawToSourceAndReceiver() external {
        SiphonDelegate delegate = install(SOURCE, 0.01 ether);
        vm.deal(SOURCE, 0.009 ether);
        vm.prank(BURNER);
        delegate.withdrawFees(0.001 ether);
        require(SOURCE.balance == 0.01 ether, "source payout");
        uint256 balanceBefore = RECEIVER.balance;
        vm.prank(BURNER);
        delegate.withdrawFees(1);
        require(RECEIVER.balance == balanceBefore + 1, "receiver payout");
    }

    // Fork block 525610889, immediately before a known active proposal vote.
    function assertTreasuryVote(bool reason) private {
        address voter = address(bytes20(hex"2a631dc66b2f0d98fbdd1552bcc95e30e83fea7a"));
        uint256 proposal = 30899737891255268968101845938744038470851421120837659745942147123102058838919;
        SiphonDelegate delegate = install(voter, 0.01 ether);
        require(!GOVERNOR.hasVoted(proposal, voter), "fixture already voted");
        vm.prank(BURNER);
        if (reason) delegate.castVoteWithReason(proposal, 1, "fork test");
        else delegate.castVote(proposal, 1);
        require(GOVERNOR.hasVoted(proposal, voter) && !GOVERNOR.hasVoted(proposal, BURNER), "wrong voter");
    }

    function testTreasuryForkVote() external { assertTreasuryVote(false); }

    function testTreasuryForkVoteWithReason() external { assertTreasuryVote(true); }

    // Use current deployed poll bytecode and set the local EVM block.number to the poll's L1 end block.
    function testOperatingForkPoll() external {
        SiphonDelegate delegate = install(SOURCE, 0.01 ether);
        vm.roll(IForkPoll(POLL).endBlock());
        vm.recordLogs();
        vm.prank(BURNER);
        delegate.voteOnPoll(POLL, 1);
        ForkVm.Log[] memory logs = vm.getRecordedLogs();
        require(logs.length == 2 && logs[0].emitter == POLL, "poll did not emit vote");
        require(logs[0].topics[1] == bytes32(uint256(uint160(SOURCE))), "wrong poll voter");
        require(abi.decode(logs[0].data, (uint256)) == 1, "wrong choice");
    }
}
