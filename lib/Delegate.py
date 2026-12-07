# Loads the Siphon delegate artifact and verifies the delegation used by each Orchestrator
import json
import os
from pathlib import Path
import stat

from eth_account import Account
from web3 import Web3


CHAIN_ID = 42161
DELEGATION_PREFIX = bytes.fromhex("ef0100")
ZERO_ADDRESS = "0x" + "00" * 20
ARTIFACT = json.loads((Path(__file__).resolve().parents[1] / "contracts" / "SiphonDelegate.json").read_text())

# Optional delegate features, matching the ALLOW_* constants in SiphonDelegate.sol
ALLOW_COMMISSION = 1
ALLOW_TREASURY_VOTE = 2
ALLOW_POLL_VOTE = 4
FEATURES = {
    ALLOW_COMMISSION: ("commission changes", "delegate_commission"),
    ALLOW_TREASURY_VOTE: ("treasury votes", "delegate_treasury_votes"),
    ALLOW_POLL_VOTE: ("poll votes", "delegate_poll_votes"),
}
REQUIRED_FEATURE = {
    "transcoder": ALLOW_COMMISSION,
    "castVote": ALLOW_TREASURY_VOTE,
    "castVoteWithReason": ALLOW_TREASURY_VOTE,
    "voteOnPoll": ALLOW_POLL_VOTE,
}


def describePermissions(permissions):
    enabled = [name for bit, (name, _) in FEATURES.items() if permissions & bit]
    return ", ".join(enabled) if enabled else "none"


### Keys and delegation code


"""
@brief Loads the raw key of an optional revocation relay from an owner-only file
"""
def loadRawKey(path):
    with Path(path).expanduser().open("rb") as key_file:
        info = os.fstat(key_file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise ValueError("Relayer key must be a regular file readable only by its owner (chmod 600)")
        key = key_file.read(129)
    if len(key) != 32:
        key = key.decode("ascii").strip()
        if len(key.removeprefix("0x")) != 64:
            raise ValueError("Relayer key must contain 32 raw bytes or 64 hex digits")
    try:
        return Account.from_key(key)
    except (TypeError, ValueError):
        raise ValueError("Invalid relayer key file") from None


def requireChain(w3):
    if w3.eth.chain_id != CHAIN_ID:
        raise ValueError("Siphon delegation requires Arbitrum One (chain ID {0})".format(CHAIN_ID))


def delegationCode(implementation):
    return DELEGATION_PREFIX + bytes.fromhex(implementation[2:])


"""
@brief Returns the implementation address encoded in an EIP-7702 delegation
"""
def getImplementation(code):
    if len(code) != 23 or not code.startswith(DELEGATION_PREFIX):
        raise ValueError("Orchestrator has no EIP-7702 delegation")
    return Web3.to_checksum_address(code[3:])


### Verify the configured wallet and policy


class Delegation:
    def __init__(self, source, burner, lpt_receiver, eth_receiver, lpt_floor, eth_reserve, withdraw_to_receiver, permissions):
        self.burner = burner
        self.implementation = None
        self.settings = {
            "source": Web3.to_checksum_address(source),
            "burner": burner.address,
            "lptReceiver": Web3.to_checksum_address(lpt_receiver),
            "ethReceiver": Web3.to_checksum_address(eth_receiver),
            "lptFloor": lpt_floor,
            "ethReserve": eth_reserve,
            "withdrawToReceiver": withdraw_to_receiver,
            "permissions": permissions,
        }
        source = self.source
        if source in (ZERO_ADDRESS, burner.address):
            raise ValueError("Source must be nonzero and distinct from the burner")
        if any(self.settings[name] in (ZERO_ADDRESS, source) for name in ("lptReceiver", "ethReceiver")):
            raise ValueError("Receivers must be nonzero and distinct from the source")
        if not all(0 <= value < 2**256 for value in (lpt_floor, eth_reserve)):
            raise ValueError("Reserves must be nonnegative and fit in uint256")
        if lpt_floor == 0:
            raise ValueError("lpt_minval must be above 0 in delegated mode, or the wallet could move the full self-bond")
        if permissions & ~sum(FEATURES) or permissions < 0:
            raise ValueError("Unknown delegate permission bits: {0}".format(permissions))

    @property
    def source(self):
        return self.settings["source"]

    def requireAllowed(self, method):
        feature = REQUIRED_FEATURE.get(method)
        if feature is not None and not self.settings["permissions"] & feature:
            name, option = FEATURES[feature]
            raise ValueError(
                "This delegate does not allow {0}. Use the original key, or set {1} = true and re-authorize with "
                "SiphonSetup.py authorize --replace".format(name, option)
            )

    def getContract(self, w3):
        return w3.eth.contract(address=self.source, abi=ARTIFACT["abi"])

    def expectedRuntime(self):
        runtime = bytearray.fromhex(ARTIFACT["deployedBytecode"][2:])
        for name, references in ARTIFACT["immutableReferences"].items():
            value = self.settings[name]
            word = (int(value, 16) if isinstance(value, str) else int(value)).to_bytes(32, "big")
            for entry in references:
                start = entry["start"]
                if entry["length"] != len(word):
                    raise ValueError("Unexpected immutable width for {0}".format(name))
                runtime[start:start + len(word)] = word
        return bytes(runtime)

    def verifyImplementation(self, w3, implementation):
        implementation = Web3.to_checksum_address(implementation)
        if w3.eth.get_code(implementation) != self.expectedRuntime():
            raise ValueError("Delegate bytecode or its immutable settings do not match this Siphon configuration")
        self.implementation = implementation

    def connect(self, w3):
        # Compare the installed code with the exact artifact and all configured immutable values.
        requireChain(w3)
        self.verifyImplementation(w3, getImplementation(w3.eth.get_code(self.source)))
        self.verifyActive(w3)

    def ensureActive(self, w3):
        if self.implementation is None or w3.eth.get_code(self.source) != delegationCode(self.implementation):
            raise ValueError("Delegation changed for {0}. Check it before resuming Siphon.".format(self.source))

    def verifyActive(self, w3):
        self.ensureActive(w3)
        if self.getContract(w3).functions.check().call({"from": self.burner.address}) is not True:
            raise ValueError("Delegate did not confirm the configured burner")

    def verifyReceipt(self, w3, receipt, selector):
        self.ensureActive(w3)
        topic = Web3.keccak(text="SiphonAction(bytes4)")
        indexed_selector = bytes(selector).ljust(32, b"\x00")
        if not any(
            log["address"].lower() == self.source.lower() and list(log["topics"]) == [topic, indexed_selector]
            for log in receipt["logs"]
        ):
            raise ValueError("Transaction did not emit the expected Siphon action")
