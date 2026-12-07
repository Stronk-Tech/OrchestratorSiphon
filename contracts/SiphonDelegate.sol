// SPDX-License-Identifier: Unlicense
pragma solidity ^0.8.24;

interface ISiphonBondingManager {
    function reward() external;
    function rewardWithHint(address prev, address next) external;
    function transferBond(address receiver, uint256 amount, address oldPrev, address oldNext, address newPrev, address newNext) external;
    function withdrawFees(address payable receiver, uint256 amount) external;
    function transcoder(uint256 rewardCut, uint256 feeShare) external;
    function getDelegator(address account) external view returns (uint256 bond, uint256 fees, address, uint256, uint256, uint256 lastClaimRound, uint256);
    function getTranscoder(address account) external view returns (uint256 lastRewardRound, uint256, uint256, uint256, uint256, uint256, uint256, uint256, uint256, uint256);
    function pendingStake(address account, uint256 round) external view returns (uint256);
    function pendingFees(address account, uint256 round) external view returns (uint256);
    function isActiveTranscoder(address account) external view returns (bool);
}

interface ISiphonRoundsManager {
    function currentRound() external view returns (uint256);
}

interface ISiphonGovernor {
    function castVote(uint256 proposalId, uint8 support) external returns (uint256);
    function castVoteWithReason(uint256 proposalId, uint8 support, string calldata reason) external returns (uint256);
}

interface ISiphonToken {
    function balanceOf(address account) external view returns (uint256);
    function transfer(address to, uint256 amount) external returns (bool);
}

interface ISiphonPoll {
    function vote(uint256 choice) external;
}

contract SiphonDelegate {
    ISiphonBondingManager private constant BONDING = ISiphonBondingManager(0x35Bcf3c30594191d53231E4FF333E8A770453e40);
    ISiphonRoundsManager private constant ROUNDS = ISiphonRoundsManager(0xdd6f56DcC28D3F5f27084381fE8Df634985cc39f);
    ISiphonGovernor private constant GOVERNOR = ISiphonGovernor(0xcFE4E2879B786C3aa075813F0E364bb5acCb6aa0);
    ISiphonToken private constant LPT = ISiphonToken(0x289ba1701C2F088cf0faf8B3705246331cB8A839);
    // Runtime hash of the Poll deployed by Livepeer's Arbitrum PollCreator.
    bytes32 private constant POLL_CODE_HASH = 0x7393ed5b1d070138ba3d9bf672ca6727559bb3fa60ac19ee9886b55b1bd9b495;

    // Optional features. Reward, bond transfers, fee withdrawals, and ETH and LPT payouts are always allowed.
    uint256 public constant ALLOW_COMMISSION = 1;
    uint256 public constant ALLOW_TREASURY_VOTE = 2;
    uint256 public constant ALLOW_POLL_VOTE = 4;
    uint256 private constant ALL_FEATURES = ALLOW_COMMISSION | ALLOW_TREASURY_VOTE | ALLOW_POLL_VOTE;

    address public immutable source;
    address public immutable burner;
    address public immutable lptReceiver;
    address payable public immutable ethReceiver;
    uint256 public immutable lptFloor;
    uint256 public immutable ethReserve;
    bool public immutable withdrawToReceiver;
    uint256 public immutable permissions;

    error InvalidConfiguration();
    error Unauthorized();
    error WrongContext();
    error RewardRequired();
    error InsufficientExcess();
    error InsufficientFees();
    error UnsupportedPoll();
    error InvalidChoice();
    error EthTransferFailed();
    error LptTransferFailed();
    error FeatureDisabled();

    event SiphonAction(bytes4 indexed selector);

    constructor(
        address source_,
        address burner_,
        address lptReceiver_,
        address payable ethReceiver_,
        uint256 lptFloor_,
        uint256 ethReserve_,
        bool withdrawToReceiver_,
        uint256 permissions_
    ) {
        if (
            source_ == address(0) || burner_ == address(0) || source_ == burner_
                || lptReceiver_ == address(0) || lptReceiver_ == source_
                || ethReceiver_ == address(0) || ethReceiver_ == source_
                // A zero floor would let the burner transfer the full self-bond, which resigns the transcoder.
                || lptFloor_ == 0 || permissions_ & ~ALL_FEATURES != 0
        ) revert InvalidConfiguration();
        source = source_;
        burner = burner_;
        lptReceiver = lptReceiver_;
        ethReceiver = ethReceiver_;
        lptFloor = lptFloor_;
        ethReserve = ethReserve_;
        withdrawToReceiver = withdrawToReceiver_;
        permissions = permissions_;
    }

    modifier onlyBurner() {
        if (block.chainid != 42161 || address(this) != source) revert WrongContext();
        if (msg.sender != burner) revert Unauthorized();
        _;
    }

    modifier allowed(uint256 feature) {
        if (permissions & feature == 0) revert FeatureDisabled();
        _;
    }

    receive() external payable {}

    function check() external view onlyBurner returns (bool) {
        return true;
    }

    function reward() external onlyBurner {
        BONDING.reward();
        emit SiphonAction(msg.sig);
    }

    function rewardWithHint(address prev, address next) external onlyBurner {
        BONDING.rewardWithHint(prev, next);
        emit SiphonAction(msg.sig);
    }

    function transferBond(uint256 amount, address oldPrev, address oldNext, address newPrev, address newNext) external onlyBurner {
        uint256 round = _rewardedRound();
        (uint256 bonded,,,,, uint256 lastClaimRound,) = BONDING.getDelegator(source);
        if (lastClaimRound < round) bonded = BONDING.pendingStake(source, round);
        if (amount == 0 || bonded < lptFloor || amount > bonded - lptFloor) revert InsufficientExcess();
        BONDING.transferBond(lptReceiver, amount, oldPrev, oldNext, newPrev, newNext);
        (uint256 remaining,,,,,,) = BONDING.getDelegator(source);
        if (remaining < lptFloor) revert InsufficientExcess();
        emit SiphonAction(msg.sig);
    }

    function withdrawFees(uint256 amount) external onlyBurner {
        uint256 round = _rewardedRound();
        (, uint256 fees,,,, uint256 lastClaimRound,) = BONDING.getDelegator(source);
        if (lastClaimRound < round) fees = BONDING.pendingFees(source, round);
        if (amount == 0 || amount > fees) revert InsufficientFees();
        address payable receiver = withdrawToReceiver && address(this).balance >= ethReserve
            ? ethReceiver : payable(source);
        BONDING.withdrawFees(receiver, amount);
        emit SiphonAction(msg.sig);
    }

    function sendEth() external onlyBurner {
        uint256 balance = address(this).balance;
        if (balance <= ethReserve) revert InsufficientExcess();
        (bool success,) = ethReceiver.call{value: balance - ethReserve}("");
        if (!success) revert EthTransferFailed();
        emit SiphonAction(msg.sig);
    }

    function sendLpt() external onlyBurner {
        uint256 balance = LPT.balanceOf(address(this));
        if (balance == 0) revert InsufficientExcess();
        if (!LPT.transfer(lptReceiver, balance)) revert LptTransferFailed();
        emit SiphonAction(msg.sig);
    }

    function transcoder(uint256 rewardCut, uint256 feeShare) external onlyBurner allowed(ALLOW_COMMISSION) {
        BONDING.transcoder(rewardCut, feeShare);
        emit SiphonAction(msg.sig);
    }

    function castVote(uint256 proposalId, uint8 support) external onlyBurner allowed(ALLOW_TREASURY_VOTE) {
        GOVERNOR.castVote(proposalId, support);
        emit SiphonAction(msg.sig);
    }

    function castVoteWithReason(uint256 proposalId, uint8 support, string calldata reason)
        external
        onlyBurner
        allowed(ALLOW_TREASURY_VOTE)
    {
        GOVERNOR.castVoteWithReason(proposalId, support, reason);
        emit SiphonAction(msg.sig);
    }

    function voteOnPoll(address poll, uint256 choice) external onlyBurner allowed(ALLOW_POLL_VOTE) {
        if (poll.codehash != POLL_CODE_HASH) revert UnsupportedPoll();
        if (choice > 1) revert InvalidChoice();
        ISiphonPoll(poll).vote(choice);
        emit SiphonAction(msg.sig);
    }

    function _rewardedRound() private view returns (uint256 round) {
        round = ROUNDS.currentRound();
        if (BONDING.isActiveTranscoder(source)) {
            (uint256 lastRewardRound,,,,,,,,,) = BONDING.getTranscoder(source);
            if (lastRewardRound != round) revert RewardRequired();
        }
    }
}
