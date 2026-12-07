# Any functions which requires reading/writing smart contracts gets dumped here
# Also connects to the RPC provider and holds accessors to the smart contracts
from datetime import datetime, timezone #< In order to update the timer for cached variables
import web3 #< Currency conversions
import sys #< To exit the program
import json #< Parse JSON ABI file
import re #< Parse proposal description
import time #< For rate limiting in chunked queries
from decimal import Decimal #< Exact conversion of configured LPT/ETH amounts to wei
# Import our own libraries
from lib import Util, State, Hints, Delegate


BONDING_CONTRACT_ADDR = '0x35Bcf3c30594191d53231E4FF333E8A770453e40'
ROUNDS_CONTRACT_ADDR = '0xdd6f56DcC28D3F5f27084381fE8Df634985cc39f'
GOVERNOR_CONTRACT_ADDR = '0xcFE4E2879B786C3aa075813F0E364bb5acCb6aa0'
POLL_CREATOR_ADDR = '0x8bb50806D60c492c0004DAD5D9627DAA2d9732E6'

# Proposal states (OpenZeppelin IGovernor)
PROPOSAL_STATE_PENDING = 0
PROPOSAL_STATE_ACTIVE = 1
PROPOSAL_STATE_CANCELED = 2
PROPOSAL_STATE_DEFEATED = 3
PROPOSAL_STATE_SUCCEEDED = 4
PROPOSAL_STATE_QUEUED = 5
PROPOSAL_STATE_EXPIRED = 6
PROPOSAL_STATE_EXECUTED = 7

PROPOSAL_STATE_NAMES = {
    0: "Pending",
    1: "Active",
    2: "Canceled",
    3: "Defeated",
    4: "Succeeded",
    5: "Queued",
    6: "Expired",
    7: "Executed"
}


### Define contracts


"""
@brief Returns a JSON object of ABI data
@param path: absolute/relative path to an ABI file
"""
def getABI(path):
    try:
        with open(path) as f:
            info_json = json.load(f)
            return info_json["abi"]
    except Exception as e:
        Util.log("Fatal error: Unable to extract ABI data: {0}".format(e), 1)
        sys.exit(1)

abi_bonding_manager = getABI(State.SIPHON_ROOT + "/contracts/BondingManager.json")
abi_rounds_manager = getABI(State.SIPHON_ROOT + "/contracts/RoundsManager.json")
treasury_manager = getABI(State.SIPHON_ROOT + "/contracts/LivepeerGovernor.json")
poll_creator_abi = getABI(State.SIPHON_ROOT + "/contracts/PollCreator.json")
poll_abi = getABI(State.SIPHON_ROOT + "/contracts/Poll.json")
# Liquid LPT held by the source, for sweep_lpt
LPT_TOKEN_ADDR = '0x289ba1701C2F088cf0faf8B3705246331cB8A839'
token_abi = [
    {"name": "balanceOf", "type": "function", "stateMutability": "view",
     "inputs": [{"name": "account", "type": "address"}], "outputs": [{"name": "", "type": "uint256"}]},
    {"name": "transfer", "type": "function", "stateMutability": "nonpayable",
     "inputs": [{"name": "to", "type": "address"}, {"name": "amount", "type": "uint256"}],
     "outputs": [{"name": "", "type": "bool"}]},
]
# connect to L2 rpc provider
provider = web3.HTTPProvider(State.L2_RPC_PROVIDER)
w3 = web3.Web3(provider)
assert w3.is_connected()
# prepare contracts
bonding_contract = w3.eth.contract(address=BONDING_CONTRACT_ADDR, abi=abi_bonding_manager)
rounds_contract = w3.eth.contract(address=ROUNDS_CONTRACT_ADDR, abi=abi_rounds_manager)
treasury_contract = w3.eth.contract(address=GOVERNOR_CONTRACT_ADDR, abi=treasury_manager)
poll_creator_contract = w3.eth.contract(address=POLL_CREATOR_ADDR, abi=poll_creator_abi)
token_contract = w3.eth.contract(address=LPT_TOKEN_ADDR, abi=token_abi)
# Only used to estimate rewards when calculating hints
controller_abi = [{"name": "getContract", "type": "function", "stateMutability": "view",
    "inputs": [{"name": "_id", "type": "bytes32"}], "outputs": [{"name": "", "type": "address"}]}]
minter_abi = [{"name": "currentMintableTokens", "type": "function", "stateMutability": "view",
    "inputs": [], "outputs": [{"name": "", "type": "uint256"}]}]


### Transaction fees


# Since Arbitrum switched to Priority Gas Auctions the priority fee (tip) gets charged on top of the base fee,
# while a tip only buys earlier ordering within a block, which none of our txs need. So we never tip and
# price every tx off the live base fee, with some headroom for fluctuations and a hard cap
GAS_HEADROOM_PERMILLE = int(round(State.GAS_HEADROOM * 1000))
GAS_CAP_WEI = int(round(State.GAS_MAX_FEE_GWEI * 1000000000))
GAS_FALLBACK_WEI = 100000000

"""
@brief Returns the EIP-1559 fee fields for a new transaction, based on the live base fee
"""
def gasParams():
    try:
        base_fee = w3.eth.get_block('latest')['baseFeePerGas']
        max_fee = min(base_fee * GAS_HEADROOM_PERMILLE // 1000, GAS_CAP_WEI)
        if base_fee >= GAS_CAP_WEI:
            Util.log("Base fee {0:.4f} gwei is at/above the cap of {1:.4f} gwei, tx will likely be rejected until the base fee drops".format(base_fee / 1e9, GAS_CAP_WEI / 1e9), 1)
        else:
            Util.log("Base fee {0:.4f} gwei, using maxFeePerGas {1:.4f} gwei, no tip".format(base_fee / 1e9, max_fee / 1e9), 2)
    except Exception as e:
        max_fee = min(GAS_FALLBACK_WEI, GAS_CAP_WEI)
        Util.log("Unable to read base fee, using fallback {0:.4f} gwei: {1}".format(max_fee / 1e9, e), 1)
    return {'maxFeePerGas': max_fee, 'maxPriorityFeePerGas': 0}

RECEIPT_TIMEOUT_SECONDS = 120
RECEIPT_POLL_SECONDS = 1

"""
@brief Waits until a transaction is mined and returns its receipt
@param transaction_hash: hash of the transaction to wait for
@note Some RPC providers answer with an empty response instead of `null` while a transaction is still pending. web3's
      wait_for_transaction_receipt fails on that, which made successful transactions look like they failed. So we poll
      ourselves and treat any error as "not mined yet" until the timeout
"""
def waitForReceipt(transaction_hash):
    deadline = time.time() + RECEIPT_TIMEOUT_SECONDS
    while True:
        try:
            return w3.eth.get_transaction_receipt(transaction_hash)
        except Exception as e:
            if time.time() >= deadline:
                raise Exception("no receipt for transaction {0} after {1} seconds: {2}".format(transaction_hash.hex(), RECEIPT_TIMEOUT_SECONDS, e))
            time.sleep(RECEIPT_POLL_SECONDS)

"""
@brief Builds, signs and sends a transaction from the Orch, then waits for it to be confirmed
@param idx: which Orch # in the set sends the transaction
@param tx: a contract function call to build the transaction from, or a dict with the fields of a plain transaction
@return the transaction receipt. Raises an exception if the transaction reverted
"""
def sendTx(idx, tx):
    orch = State.orchestrators[idx]
    if getattr(orch, "delegation", None) is not None:
        raise ValueError("Delegated orchestrators require an explicit Siphon action")
    sender = orch.source_checksum_address
    tx_params = {
        "from": sender,
        **gasParams(),
        "nonce": w3.eth.get_transaction_count(sender)
    }
    if isinstance(tx, dict):
        transaction_obj = {**tx, **tx_params}
    else:
        transaction_obj = tx.build_transaction(tx_params)
    return broadcastTx(transaction_obj, orch.source_private_key)


def broadcastTx(transaction_obj, key):
    signed_transaction = w3.eth.account.sign_transaction(transaction_obj, key)
    transaction_hash = w3.eth.send_raw_transaction(signed_transaction.raw_transaction)
    Util.log("Initiated transaction with hash {0}".format(transaction_hash.hex()), 2)
    # Wait for transaction to be confirmed
    receipt = waitForReceipt(transaction_hash)
    # A mined transaction can still have reverted
    if receipt['status'] != 1:
        raise Exception("transaction {0} reverted on-chain".format(transaction_hash.hex()))
    return receipt


"""
@brief Builds the expected delegation settings from the orchestrator and its configured wallet
"""
def getDelegation(orch, wallet_key):
    return Delegate.Delegation(
        orch._source_address, w3.eth.account.from_key(wallet_key),
        orch._target_address_lpt, orch._target_address_eth,
        toWei(State.LPT_MINVAL), toWei(State.ETH_MINVAL), State.WITHDRAW_TO_RECEIVER,
        State.DELEGATE_COMMISSION * Delegate.ALLOW_COMMISSION
        | State.DELEGATE_TREASURY_VOTES * Delegate.ALLOW_TREASURY_VOTE
        | State.DELEGATE_POLL_VOTES * Delegate.ALLOW_POLL_VOTE,
    )


"""
@brief Sends a Siphon action through the delegate or as a direct transaction
"""
def sendAction(idx, direct_tx, method, *args):
    delegation = getattr(State.orchestrators[idx], "delegation", None)
    if delegation is None:
        return sendTx(idx, direct_tx)
    delegation.requireAllowed(method)
    delegation.ensureActive(w3)
    burner = delegation.burner
    nonce = w3.eth.get_transaction_count(burner.address, "latest")
    if w3.eth.get_transaction_count(burner.address, "pending") != nonce:
        raise ValueError("Burner {0} has a pending transaction".format(burner.address))
    function = getattr(delegation.getContract(w3).functions, method)(*args)
    tx = function.build_transaction({"from": burner.address, "nonce": nonce, "chainId": Delegate.CHAIN_ID, **gasParams()})
    delegation.ensureActive(w3)
    receipt = broadcastTx(tx, burner.key)
    delegation.verifyReceipt(w3, receipt, web3.Web3.to_bytes(hexstr=tx["data"])[:4])
    return receipt


def checkDelegation(idx):
    delegation = getattr(State.orchestrators[idx], "delegation", None)
    if delegation is None:
        return True
    try:
        delegation.ensureActive(w3)
        return True
    except Exception as error:
        Util.log(str(error), 1)
        return False


### Governance & Treasury logic


def printProgressBar(current, total, prefix='', length=30, extra=''):
    """Print a progress bar to stdout with optional extra info."""
    percent = current / total if total > 0 else 1
    filled = int(length * percent)
    bar = '█' * filled + '░' * (length - filled)
    print(f'\r{prefix} |{bar}| {percent*100:.1f}% {extra}', end='', flush=True)
    if current >= total:
        print()  # Newline when done


def getLogsInChunks(event, from_block, to_block):
    """
    Query event logs with adaptive block range and rate limiting.
    - Auto-discovers max block range (starts large, halves on error)
    - Auto-adjusts request rate (slows on rate limit)
    """
    all_logs = []
    current = from_block

    # Adaptive parameters - once reduced, stays reduced
    chunk_size = 500000  # Start optimistic (500k blocks)
    min_chunk = 1000     # Don't go below 1k
    delay = 0.01         # Start fast (100 req/s)
    max_delay = 0.5      # Max 2 req/s if heavily rate limited

    total_blocks = to_block - from_block
    retries = 0
    max_retries = 3

    while current <= to_block:
        end = min(current + chunk_size - 1, to_block)
        try:
            logs = event.get_logs(from_block=current, to_block=end)
            all_logs.extend(logs)
            retries = 0  # Reset on success

            # Update progress bar with details
            progress = current - from_block
            rate = 1 / delay if delay > 0 else 100
            extra = f"[{current:,}-{end:,}] chunk={chunk_size:,} rate={rate:.0f}/s"
            printProgressBar(progress, total_blocks, prefix='Scanning', extra=extra)

            current = end + 1
            time.sleep(delay)

        except Exception as e:
            # Get full error details
            error_type = type(e).__name__
            error_msg = str(e)
            error_str = error_msg.lower()

            # If exception has nested cause, get that too
            if hasattr(e, '__cause__') and e.__cause__:
                error_msg = f"{error_msg} | Cause: {e.__cause__}"
            if hasattr(e, 'args') and e.args:
                error_msg = f"{error_type}: {e.args}"

            # Clear progress bar line before logging errors
            print()

            # Timeout / temporary error - just retry (check first!)
            if any(x in error_str for x in ['timeout', 'deadline', 'connection']):
                Util.log("Timeout on blocks {0}-{1}, retrying: {2}".format(current, end, error_msg), 2)
                time.sleep(1)
                continue  # Retry same range

            # Rate limited - slow down (permanently)
            if any(x in error_str for x in ['rate', '429', 'too many requests']):
                delay = min(max_delay, delay * 2)
                Util.log("Rate limited, slowing to {0:.2f}s delay: {1}".format(delay, error_msg), 2)
                time.sleep(delay)
                continue  # Retry

            # Block range too large - halve it (permanently)
            if any(x in error_str for x in ['range', 'limit', '422', 'block', '10000']):
                if chunk_size > min_chunk:
                    chunk_size = chunk_size // 2
                    Util.log("Reducing chunk size to {0} blocks: {1}".format(chunk_size, error_msg), 2)
                    continue  # Retry same range with smaller chunk

            # Other error - retry up to max_retries, then skip
            retries += 1
            if retries <= max_retries:
                Util.log("Error querying blocks {0}-{1} (retry {2}/{3}): {4}".format(
                    current, end, retries, max_retries, error_msg), 1)
                time.sleep(1)
                continue
            else:
                Util.log("Giving up on blocks {0}-{1} after {2} retries: {3}".format(
                    current, end, max_retries, error_msg), 1)
                retries = 0
                current = end + 1
                time.sleep(0.5)

    # Final progress
    printProgressBar(total_blocks, total_blocks, prefix='Scanning', extra=f"Done! Found {len(all_logs)} events")
    return all_logs


def getProposalState(proposalId):
    """Get current state of a proposal (1 = Active)."""
    try:
        return treasury_contract.functions.state(proposalId).call()
    except Exception as e:
        Util.log("Unable to get proposal state: {0}".format(e), 1)
        return -1


def getVotingWindow():
    """
    Get the block range where active proposals can exist.
    Livepeer Governor uses rounds. roundLength is in L1 blocks (~12s each).
    We need to convert to L2 blocks (~0.25s each) for searching.
    """
    try:
        voting_delay = treasury_contract.functions.votingDelay().call()
        voting_period = treasury_contract.functions.votingPeriod().call()
        round_length_l1 = rounds_contract.functions.roundLength().call()

        # Convert L1 blocks to L2 blocks (L1 ~12s, L2 ~0.25s)
        l1_to_l2_ratio = 48  # 12s / 0.25s = 48 L2 blocks per L1 block
        round_length_l2 = round_length_l1 * l1_to_l2_ratio

        total_rounds = voting_delay + voting_period
        total_blocks = total_rounds * round_length_l2

        Util.log("Voting window: {0} rounds ({1} delay + {2} period) = {3} L2 blocks".format(
            total_rounds, voting_delay, voting_period, total_blocks), 2)
        return total_blocks
    except Exception as e:
        Util.log("Could not get voting parameters: {0}".format(e), 1)
        # Fallback: ~2 weeks on Arbitrum
        return 5_000_000


"""
@brief Returns all currently ACTIVE governance proposals
"""
def getProposals():
    try:
        current_block = w3.eth.block_number

        # Get voting window from contract (votingDelay + votingPeriod)
        voting_window = getVotingWindow()
        buffer_blocks = 50000  # Small buffer for safety
        from_block = max(0, current_block - voting_window - buffer_blocks)

        Util.log("Searching for proposals from block {0} to {1}".format(from_block, current_block), 2)

        # Query in adaptive chunks
        raw_proposals = getLogsInChunks(
            treasury_contract.events.ProposalCreated(),
            from_block,
            current_block
        )

        if not raw_proposals:
            Util.log("No proposals found in search range", 2)
            return []

        # Filter for ACTIVE proposals only
        Util.log("Found {0} proposals, checking states...".format(len(raw_proposals)), 2)
        active_proposals = []
        for proposal in raw_proposals:
            proposal_id = proposal.args.proposalId
            state = getProposalState(proposal_id)
            state_name = PROPOSAL_STATE_NAMES.get(state, f"Unknown({state})")
            title_and_body = proposal.args.description.split("\n")
            title = re.sub(r'^#+\s*', "", title_and_body[0])

            Util.log("Proposal '{0}' state: {1}".format(title[:50], state_name), 2)

            if state == PROPOSAL_STATE_ACTIVE:
                active_proposals.append({
                    "proposalId": proposal_id,
                    "proposer": proposal.args.proposer,
                    "targets": proposal.args.targets,
                    "voteStart": proposal.args.voteStart,
                    "voteEnd": proposal.args.voteEnd,
                    "title": title
                })

        Util.log("Found {0} active proposals".format(len(active_proposals)), 2)
        return active_proposals

    except Exception as e:
        Util.log("Unable to retrieve treasury proposals: {0}".format(e), 1)
        return []

"""
@brief Returns current vote counters
"""
def getVotes(proposalId):
    try:
        votes = []
        rawVotes = treasury_contract.functions.proposalVotes(proposalId).call()
        for vote in rawVotes:
            votes.append(web3.Web3.from_wei(vote, 'ether'))
        return votes
    except Exception as e:
        Util.log("Unable to retrieve votes: '{0}'".format(e), 1)

"""
@brief Checks whether the wallet has already voted
"""
def hasVoted(proposalId, address):
    try:
        return treasury_contract.functions.hasVoted(proposalId, address).call()
    except Exception as e:
        Util.log("Unable to check for voting status: '{0}'".format(e), 1)

"""
@brief Checks whether the wallet has already voted
"""
def doCastVote(idx, proposalId, value):
    try:
        # Build, sign and send the transaction, then wait for it to be confirmed
        sendAction(idx, treasury_contract.functions.castVote(proposalId, value), "castVote", proposalId, value)
        Util.log('Voted successfully', 2)
    except Exception as e:
        Util.log("Unable to vote: '{0}'".format(e), 1)

"""
@brief Checks whether the wallet has already voted
"""
def doCastVoteWithReason(idx, proposalId, value, reason):
    try:
        # Build, sign and send the transaction, then wait for it to be confirmed
        sendAction(idx, treasury_contract.functions.castVoteWithReason(proposalId, value, reason),
                   "castVoteWithReason", proposalId, value, reason)
        Util.log('Voted successfully', 2)
    except Exception as e:
        Util.log("Unable to vote: '{0}'".format(e), 1)


### LIP Governance Polls


def getPollWindow():
    """Get the block range where open polls can exist based on POLL_PERIOD."""
    try:
        poll_period_l1 = poll_creator_contract.functions.POLL_PERIOD().call()
        # Convert L1 blocks to L2 blocks (L1 ~12s, L2 ~0.25s)
        l1_to_l2_ratio = 48
        poll_period_l2 = poll_period_l1 * l1_to_l2_ratio
        buffer_blocks = 50000
        Util.log("Poll period: {0} L1 blocks = {1} L2 blocks".format(poll_period_l1, poll_period_l2), 2)
        return poll_period_l2 + buffer_blocks
    except Exception as e:
        Util.log("Could not get poll period: {0}".format(e), 1)
        # Fallback: ~10 days on Arbitrum at 0.25s/block
        return 3_500_000

def getPolls():
    """Returns all LIP governance polls within the search window."""
    try:
        current_block = w3.eth.block_number
        poll_window = getPollWindow()
        from_block = max(0, current_block - poll_window)

        Util.log("Searching for LIP polls from block {0} to {1}".format(from_block, current_block), 2)

        raw_polls = getLogsInChunks(
            poll_creator_contract.events.PollCreated(),
            from_block,
            current_block
        )

        if not raw_polls:
            Util.log("No polls found in search range", 2)
            return []

        Util.log("Found {0} polls".format(len(raw_polls)), 2)
        polls = []
        for poll in raw_polls:
            polls.append({
                "pollAddress": poll.args.poll,
                "proposal": poll.args.proposal.hex() if isinstance(poll.args.proposal, bytes) else poll.args.proposal
            })

        return polls
    except Exception as e:
        Util.log("Unable to retrieve LIP polls: {0}".format(e), 1)
        return []

def getVoteStatus(pollAddress, voterAddress):
    """Check if wallet voted on poll. Returns (hasVoted, choiceId) where 0=Yes, 1=No."""
    try:
        poll_contract = w3.eth.contract(address=pollAddress, abi=poll_abi)
        current_block = w3.eth.block_number
        poll_window = getPollWindow()
        from_block = max(0, current_block - poll_window)
        votes = poll_contract.events.Vote.get_logs(
            from_block=from_block,
            argument_filters={'voter': voterAddress}
        )
        if votes:
            return (True, votes[-1].args.choiceID)
        return (False, None)
    except Exception as e:
        Util.log("Unable to check poll vote status: '{0}'".format(e), 1)
        return (False, None)

def doCastPollVote(idx, pollAddress, choiceId):
    """Cast vote on LIP poll. choiceId: 0=Yes, 1=No."""
    try:
        poll_contract = w3.eth.contract(address=pollAddress, abi=poll_abi)
        # Build, sign and send the transaction, then wait for it to be confirmed
        sendAction(idx, poll_contract.functions.vote(choiceId), "voteOnPoll", pollAddress, choiceId)
        Util.log('Poll vote cast successfully', 2)
    except Exception as e:
        Util.log("Unable to vote on poll: '{0}'".format(e), 1)


### Transcoder pool hints


# Gives Hints read access to the transcoder pool
class PoolChain:
    def current_round(self):
        return rounds_contract.functions.currentRound().call()
    def max_size(self):
        return bonding_contract.functions.getTranscoderPoolMaxSize().call()
    def first(self):
        return bonding_contract.functions.getFirstTranscoderInPool().call()
    def next(self, address):
        return bonding_contract.functions.getNextTranscoderInPool(web3.Web3.to_checksum_address(address)).call()
    def stake(self, address):
        return bonding_contract.functions.transcoderTotalStake(web3.Web3.to_checksum_address(address)).call()

pool_chain = PoolChain()

"""
@brief Estimates the LPT the Orch's stake grows by when calling reward, mirroring BondingManager._rewardWithHint
@param idx: which Orch # in the set to check
@return estimated reward in wei, or 0 if it cannot be estimated
@note Only used for hints, which still work when slightly off: the contract searches from the hinted position
"""
def estimateReward(idx):
    try:
        address = State.orchestrators[idx].source_checksum_address
        current_round = rounds_contract.functions.currentRound().call()
        # getTranscoder returns lastActiveStakeUpdateRound at index 3
        last_update_round = bonding_contract.functions.getTranscoder(address).call()[3]
        stake_round = current_round if last_update_round >= current_round else last_update_round
        # getTranscoderEarningsPoolForRound returns totalStake at index 0
        orch_stake = bonding_contract.functions.getTranscoderEarningsPoolForRound(address, stake_round).call()[0]
        total_stake = bonding_contract.functions.currentRoundTotalActiveStake().call()
        controller = w3.eth.contract(address=bonding_contract.functions.controller().call(), abi=controller_abi)
        minter = w3.eth.contract(address=controller.functions.getContract(web3.Web3.keccak(text="Minter")).call(), abi=minter_abi)
        mintable = minter.functions.currentMintableTokens().call()
        if total_stake == 0:
            return 0
        reward = mintable * orch_stake // total_stake
        # Treasury cut uses PreciseMathUtils, with 100% = 10^27
        treasury_cut = bonding_contract.functions.treasuryRewardCutRate().call()
        return reward - reward * treasury_cut // 10**27
    except Exception as e:
        Util.log("Unable to estimate reward for hints, assuming 0: {0}".format(e), 2)
        return 0

"""
@brief Converts hints to checksummed addresses for a contract call
"""
def checksumHints(hints):
    return [web3.Web3.to_checksum_address(address) for pair in hints for address in pair]


### Round refresh logic


"""
@brief Refreshes the current round number
"""
def refreshRound():
    try:
        this_round = rounds_contract.functions.currentRound().call()
        State.previous_round_refresh = datetime.now(timezone.utc).timestamp()
        Util.log("Current round number is {0}".format(this_round), 2)
        State.current_round_num = this_round
    except Exception as e:
        Util.log("Unable to refresh round number: {0}".format(e), 1)

"""
@brief Refreshes the current round lock status
"""
def refreshLock():
    try:
        new_lock = rounds_contract.functions.currentRoundLocked().call()
        Util.log("Current round lock status is {0}".format(new_lock), 2)
        State.current_round_is_locked = new_lock
    except Exception as e:
        # Fail safe: if we can't read lock status, assume unlocked so we never transfer on stale data
        State.current_round_is_locked = False
        Util.log("Unable to refresh round lock status: {0}".format(e), 1)

"""
@brief Refreshes the last round the orch called reward
@param idx: which Orch # in the set to check
"""
def refreshRewardRound(idx):
    try:
        # getTranscoder       returns [lastRewardRound, rewardCut, feeShare, 
        #                              lastActiveStakeUpdateRound, activationRound, deactivationRound,
        #                              activeCumulativeRewards, cumulativeRewards, cumulativeFees,
        #                              lastFeeRound]
        orchestrator_info = bonding_contract.functions.getTranscoder(State.orchestrators[idx].source_checksum_address).call()
        State.orchestrators[idx].previous_reward_round = orchestrator_info[0]
        State.orchestrators[idx].previous_round_refresh = datetime.now(timezone.utc).timestamp()
        Util.log("Latest reward round for {0} is {1}".format(State.orchestrators[idx].source_address, State.orchestrators[idx].previous_reward_round), 2)
    except Exception as e:
        Util.log("Unable to refresh last reward round: {0}".format(e), 1)


### Orch LPT logic


"""
@brief Converts a configured LPT or ETH amount to wei without floating point errors
@param value: amount in LPT or ETH
"""
def toWei(value):
    return web3.Web3.to_wei(Decimal(str(value)), 'ether')

"""
@brief Returns how much stake and fees the Orch can move right now, in wei
@param idx: which Orch # in the set to check
@return dict with 'stake' and 'fees' which can be moved right now, plus 'pending_stake' and 'pending_fees' as reported by
        pendingStake and pendingFees. Raises an exception on RPC errors
@note pendingStake and pendingFees always include the rewards and fees the Orch earned in the current round. Earnings are
      only claimed once per round though (by the first transferBond or withdrawFees of that round), so anything earned after
      that claim cannot be moved until the next round
"""
def getClaimable(idx):
    address = State.orchestrators[idx].source_checksum_address
    current_round = rounds_contract.functions.currentRound().call()
    # getDelegator returns [bondedAmount, fees, delegateAddress, delegatedAmount, startRound, lastClaimRound, nextUnbondingLockId]
    delegator = bonding_contract.functions.getDelegator(address).call()
    pending_stake = bonding_contract.functions.pendingStake(address, current_round).call()
    pending_fees = bonding_contract.functions.pendingFees(address, current_round).call()
    if delegator[5] < current_round:
        # The next transferBond or withdrawFees claims everything up to and including the current round
        return {'stake': pending_stake, 'fees': pending_fees, 'pending_stake': pending_stake, 'pending_fees': pending_fees}
    # Already claimed this round: only what has been claimed into the delegator can be moved
    return {'stake': delegator[0], 'fees': delegator[1], 'pending_stake': pending_stake, 'pending_fees': pending_fees}

"""
@brief Refresh Delegator amount of LPT available for withdrawal
@param idx: which Orch # in the set to check
"""
def refreshStake(idx):
    try:
        claimable = getClaimable(idx)
        available_lpt = web3.Web3.from_wei(claimable['stake'], 'ether')
        State.orchestrators[idx].balance_LPT_pending = available_lpt
        State.orchestrators[idx].previous_LPT_refresh = datetime.now(timezone.utc).timestamp()
        Util.log("{0} currently has {1:.2f} LPT available for unstaking".format(State.orchestrators[idx].source_address, available_lpt), 2)
        if claimable['pending_stake'] > claimable['stake']:
            Util.log("{0} earned another {1:.2f} LPT after claiming this round, which becomes available next round".format(State.orchestrators[idx].source_address, web3.Web3.from_wei(claimable['pending_stake'] - claimable['stake'], 'ether')), 2)
    except Exception as e:
        Util.log("Unable to refresh stake: '{0}'".format(e), 1)

"""
@brief Checks whether transferBond is allowed to claim earnings for the LPT receiver, mirroring BondingManager._authorizeClaimEarnings
@param idx: which Orch # in the set to check
@return True if the transfer can go ahead. Raises an exception on RPC errors
@note A separate receiver must authorize the source as a bonder. transferBond also claims the receiver's earnings,
      so an active delegate must have rewarded this round unless the receiver already claimed.
"""
def canTransferBondToReceiver(idx):
    orch = State.orchestrators[idx]
    receiver = orch.receiver_checksum_address_LPT
    source = orch.source_checksum_address
    if receiver == source:
        return True
    if not isBonderAuthorized(receiver, source):
        Util.log(
            "Skipping bond transfer. From LPT receiver {0}, call setThirdPartyBonderAuthorization({1}, true) "
            "on the Arbitrum One BondingManager at {2}.".format(receiver, source, BONDING_CONTRACT_ADDR),
            1,
        )
        return False
    # DelegatorStatus: 0 = Pending, 1 = Bonded, 2 = Unbonded
    if bonding_contract.functions.delegatorStatus(receiver).call() == 2:
        return True
    receiver_info = bonding_contract.functions.getDelegator(receiver).call()
    delegate = receiver_info[2]
    if not bonding_contract.functions.isActiveTranscoder(delegate).call():
        return True
    current_round = rounds_contract.functions.currentRound().call()
    if receiver_info[5] == current_round:
        return True
    if bonding_contract.functions.getTranscoder(delegate).call()[0] == current_round:
        return True
    Util.log("Waiting for {0}, the Orchestrator of LPT receiver {1}, to call reward this round before transferring bond".format(delegate, receiver), 2)
    return False


def isBonderAuthorized(receiver, source):
    return bonding_contract.functions.isThirdPartyBonderAuthorized(receiver, source).call()

"""
@brief Transfers all but LPT_MINVAL LPT stake to the configured destination wallet
@param idx: which Orch # in the set to check
"""
def doTransferBond(idx):
    try:
        # Use live values rather than the cached balance, since claiming earlier this round changes what can be moved
        transfer_amount = getClaimable(idx)['stake'] - toWei(State.LPT_MINVAL)
        if transfer_amount <= 0:
            Util.log("Not transferring bond, as there is nothing left above the minimum self-stake", 2)
            return
        if not canTransferBondToReceiver(idx):
            return
        Util.log("Going to transfer {0} LPTU bond to {1}".format(transfer_amount, State.orchestrators[idx].receiver_address_LPT), 2)
        # transferBond first unbonds from the Orch, then rebonds to the receiver's Orchestrator, which is the Orch itself
        # if the receiver is not delegated yet
        receiver_info = bonding_contract.functions.getDelegator(State.orchestrators[idx].receiver_checksum_address_LPT).call()
        receiver_delegate = receiver_info[2]
        if receiver_delegate == web3.constants.ADDRESS_ZERO and receiver_info[0] == 0:
            receiver_delegate = State.orchestrators[idx].source_checksum_address
        hints = Hints.calculateHints(pool_chain, [(State.orchestrators[idx].source_checksum_address, -transfer_amount), (receiver_delegate, transfer_amount)])
        if hints is None:
            hints = [(web3.constants.ADDRESS_ZERO, web3.constants.ADDRESS_ZERO)] * 2
        # Build, sign and send the transaction, then wait for it to be confirmed
        hints = checksumHints(hints)
        sendAction(idx, bonding_contract.functions.transferBond(
            State.orchestrators[idx].receiver_checksum_address_LPT, transfer_amount, *hints),
            "transferBond", transfer_amount, *hints)
        Util.log('Transfer bond success.', 2)
    except Exception as e:
        Util.log("Unable to transfer bond: {0}".format(e), 1)

"""
@brief Calls reward for the Orchestrator
@param idx: which Orch # in the set to call reward for
"""
def doCallReward(idx):
    try:
        Util.log("Calling reward for {0}".format(State.orchestrators[idx].source_address), 2)
        hints = Hints.calculateHints(pool_chain, [(State.orchestrators[idx].source_checksum_address, estimateReward(idx))])
        # Build, sign and send the transaction, then wait for it to be confirmed
        if hints is None:
            sendAction(idx, bonding_contract.functions.reward(), "reward")
        else:
            hints = checksumHints(hints)
            sendAction(idx, bonding_contract.functions.rewardWithHint(*hints), "rewardWithHint", *hints)
        Util.log('Call to reward success.', 2)
    except Exception as e:
        Util.log("Unable to call reward: {0}".format(e), 1)

"""
@brief Sets commission rates as a transcoder
@param idx: which Orch # in the set to set rates for
@param reward_percent_to_keep: % of rewards to keep as orchestrator (e.g., 30 for 30%)
@param fee_percent_to_keep: % of fees to keep as orchestrator (e.g., 30 for 30%)
"""
def doTranscoder(idx, reward_percent_to_keep, fee_percent_to_keep):
    try:
        # Convert percentages to the format expected by the smart contract
        # rewardCut: % of rewards orchestrator keeps (multiply by 10000 for precision)
        reward_cut = int(reward_percent_to_keep * 10000)
        # feeShare: % of fees that go to delegators (100% - orchestrator's %)
        fee_share = int((100 - fee_percent_to_keep) * 10000)

        Util.log("Setting transcoder rates for {0}: keeping {1}% of rewards, keeping {2}% of fees".format(
            State.orchestrators[idx].source_address, reward_percent_to_keep, fee_percent_to_keep), 2)
        Util.log("Contract parameters: rewardCut={0}, feeShare={1}".format(reward_cut, fee_share), 2)

        # Build, sign and send the transaction, then wait for it to be confirmed
        sendAction(idx, bonding_contract.functions.transcoder(reward_cut, fee_share),
                   "transcoder", reward_cut, fee_share)
        Util.log('Transcoder rates set successfully', 2)
    except Exception as e:
        Util.log("Unable to set transcoder rates: {0}".format(e), 1)


### Orchestrator ETH logic


"""
@brief Refreshes pending ETH fees
@param idx: which Orch # in the set to check
"""
def refreshFees(idx):
    try:
        claimable = getClaimable(idx)
        available_eth = web3.Web3.from_wei(claimable['fees'], 'ether')
        State.orchestrators[idx].balance_ETH_pending = available_eth
        State.orchestrators[idx].previous_ETH_refresh = datetime.now(timezone.utc).timestamp()
        Util.log("{0} has {1:.6f} ETH in pending fees".format(State.orchestrators[idx].source_address, available_eth), 2)
        if claimable['pending_fees'] > claimable['fees']:
            extra = web3.Web3.from_wei(claimable['pending_fees'] - claimable['fees'], 'ether')
            Util.log(
                "{0} has {1:.6f} ETH in pending transcoder fees that cannot be withdrawn until a later round. "
                "This excludes any stake share missed by claiming early.".format(State.orchestrators[idx].source_address, extra),
                2,
            )
    except Exception as e:
        Util.log("Unable to refresh fees: '{0}'".format(e), 1)

"""
@brief Withdraws all fees to the receiver wallet
@param idx: which Orch # in the send from
"""
def doWithdrawFees(idx):
    try:
        # Use live values rather than the cached balance, since claiming earlier this round changes what can be withdrawn
        transfer_amount = getClaimable(idx)['fees']
        if transfer_amount <= 0:
            Util.log("Not withdrawing fees, as there are no withdrawable fees", 2)
            return
        if getattr(State.orchestrators[idx], "delegation", None) is not None:
            sendAction(idx, None, "withdrawFees", transfer_amount)
            Util.log("Withdrew {0} wei using the delegate's fee routing policy".format(transfer_amount), 2)
            return
        receiver_address = State.orchestrators[idx].source_checksum_address
        if not State.WITHDRAW_TO_RECEIVER:
            Util.log("Withdrawing {0} WEI to {1}".format(transfer_amount, State.orchestrators[idx].source_address), 2)
        elif State.orchestrators[idx].balance_ETH < State.ETH_MINVAL:
            Util.log("{0} has a balance of {1:.4f} ETH. Withdrawing fees to the Orch wallet to maintain the minimum balance of {2:.4f}".format(State.orchestrators[idx].source_address, State.orchestrators[idx].balance_ETH, State.ETH_MINVAL), 2)
        else:
            receiver_address = State.orchestrators[idx].target_checksum_address_ETH
            Util.log("Withdrawing {0} WEI directly to receiver wallet {1}".format(transfer_amount, State.orchestrators[idx].target_address_ETH), 2)
        # Build, sign and send the transaction, then wait for it to be confirmed
        sendTx(idx, bonding_contract.functions.withdrawFees(receiver_address, transfer_amount))
        Util.log('Withdraw fees success.', 2)
    except Exception as e:
        Util.log("Unable to withdraw fees: '{0}'".format(e), 1)

"""
@brief Updates known ETH balance of the Orch
@param idx: which Orch # in the set to check
"""
def checkEthBalance(idx):
    try:
        balance_wei = w3.eth.get_balance(State.orchestrators[idx].source_checksum_address)
        balance_ETH = web3.Web3.from_wei(balance_wei, 'ether')
        State.orchestrators[idx].balance_ETH = balance_ETH
        Util.log("{0} currently has {1:.4f} ETH in their wallet".format(State.orchestrators[idx].source_address, balance_ETH), 2)
        delegation = getattr(State.orchestrators[idx], "delegation", None)
        if delegation is not None:
            burner_eth = web3.Web3.from_wei(w3.eth.get_balance(delegation.burner.address), "ether")
            if burner_eth < State.BURNER_ETH_WARN:
                Util.log("Burner {0} has {1:.6f} ETH left to pay for Siphon transactions".format(
                    delegation.burner.address, burner_eth), 1)
            if balance_ETH < State.ETH_WARN:
                Util.log(
                    "Source {0} has {1:.6f} ETH for other Livepeer transactions and a source-funded revoke, "
                    "below its configured warning level".format(delegation.source, balance_ETH),
                    1,
                )
        elif balance_ETH < State.ETH_WARN:
            Util.log("{0} should top up their ETH balance ASAP!".format(State.orchestrators[idx].source_address), 1)
    except Exception as e:
        Util.log("Unable to get ETH balance: '{0}'".format(e), 1)

"""
@brief Updates the liquid (unbonded) LPT balance of the Orch
@param idx: which Orch # in the set to check
"""
def refreshLiquidLpt(idx):
    try:
        balance = token_contract.functions.balanceOf(State.orchestrators[idx].source_checksum_address).call()
        State.orchestrators[idx].balance_LPT_liquid = web3.Web3.from_wei(balance, 'ether')
        Util.log("{0} has {1:.2f} liquid LPT".format(State.orchestrators[idx].source_address, State.orchestrators[idx].balance_LPT_liquid), 3)
    except Exception as e:
        Util.log("Unable to get liquid LPT balance: '{0}'".format(e), 1)

"""
@brief Transfers all liquid LPT to the LPT receiver
@param idx: which Orch # in the set to use
"""
def doSendLpt(idx):
    try:
        orch = State.orchestrators[idx]
        if orch.receiver_checksum_address_LPT == orch.source_checksum_address:
            Util.log("Not sending liquid LPT, as the LPT receiver is the source", 2)
            return
        amount = token_contract.functions.balanceOf(orch.source_checksum_address).call()
        if amount <= 0:
            return
        Util.log("Sending {0} wei of liquid LPT to {1}".format(amount, orch.receiver_checksum_address_LPT), 2)
        sendAction(idx, token_contract.functions.transfer(orch.receiver_checksum_address_LPT, amount), "sendLpt")
        Util.log('Transfer liquid LPT success.', 2)
    except Exception as e:
        Util.log("Unable to send liquid LPT: {0}".format(e), 1)

"""
@brief Transfers all ETH minus ETH_MINVAL to the receiver wallet
@param idx: which Orch # in the set to use
"""
def doSendFees(idx):
    try:
        transfer_amount = w3.eth.get_balance(State.orchestrators[idx].source_checksum_address) - toWei(State.ETH_MINVAL)
        if transfer_amount <= 0:
            Util.log("Not sending ETH, as there is nothing left above the minimum balance", 2)
            return
        Util.log("Should transfer {0} wei to {1}".format(transfer_amount, State.orchestrators[idx].target_checksum_address_ETH), 2)
        # Build, sign and send the transaction, then wait for it to be confirmed
        sendAction(idx, {
            'to': State.orchestrators[idx].target_checksum_address_ETH,
            'value': transfer_amount,
            'gas': 300000,
            'chainId': 42161
        }, "sendEth")
        Util.log('Transfer ETH success.', 2)
    except Exception as e:
        Util.log("Unable to send ETH: {0}".format(e), 1)
