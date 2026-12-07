#!/usr/bin/env python3
"""Deploy, authorize, rotate, or revoke a Siphon delegate from a trusted machine."""

import argparse #< Setup commands and their arguments
from getpass import getpass #< Prompt without displaying the keystore password
import json #< Write the encrypted wallet keystore
import os
from pathlib import Path
import sys

from eth_account import Account
import rlp #< Derive the address of the wallet's most recent CREATE deployment
from web3 import Web3

# Import our own libraries
from lib import Delegate


SET_CODE_MIN_GAS = 100_000


### Wallet and delegation transactions


"""
@brief Creates an encrypted signing wallet keystore without overwriting an existing file
"""
def newBurner(path):
    password = getpass("Password for the new wallet keystore: ")
    if not password or password != getpass("Repeat the new wallet password: "):
        raise ValueError("The wallet password must be nonempty and match its confirmation")
    account = Account.create()
    encrypted = Account.encrypt(account.key, password)
    fd = os.open(Path(path).expanduser(), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as file:
        json.dump(encrypted, file)
    print("Wallet {0} created at {1}. Fund it with Arbitrum One ETH.".format(account.address, path))


"""
@brief Returns the latest transaction nonce after checking for pending transactions
"""
def settledNonce(w3, address):
    nonce = w3.eth.get_transaction_count(address, "latest")
    if w3.eth.get_transaction_count(address, "pending") != nonce:
        raise ValueError("{0} has pending transactions. Wait for them to settle and retry.".format(address))
    return nonce


"""
@brief Deploys the immutable delegate and verifies the exact deployed bytecode
"""
def deploy(contract, delegation):
    w3 = contract.w3
    Delegate.requireChain(w3)
    constructor = w3.eth.contract(abi=Delegate.ARTIFACT["abi"], bytecode=Delegate.ARTIFACT["bytecode"])
    burner = delegation.burner
    transaction = constructor.constructor(*delegation.settings.values()).build_transaction({
        "from": burner.address, "nonce": settledNonce(w3, burner.address),
        "chainId": Delegate.CHAIN_ID, **contract.gasParams(),
    })
    receipt = contract.broadcastTx(transaction, burner.key)
    delegation.verifyImplementation(w3, receipt["contractAddress"])
    return delegation.implementation


"""
@brief Recovers a completed deployment when authorization failed before a transaction was accepted
@return The deployed address if its exact bytecode and immutable settings match, otherwise None
"""
def resumeDeployment(w3, delegation):
    wallet = delegation.burner.address
    nonce = settledNonce(w3, wallet)
    if nonce == 0:
        return None
    creation = rlp.encode([Web3.to_bytes(hexstr=wallet), nonce - 1])
    implementation = Web3.to_checksum_address(Web3.keccak(creation)[-20:])
    try:
        delegation.verifyImplementation(w3, implementation)
    except ValueError:
        return None
    return implementation


"""
@brief Installs the delegate signed by the OG wallet and verifies access from the signing wallet
"""
def activate(contract, delegation, source_account, expected_previous):
    if source_account.address != delegation.source:
        raise ValueError("Source keystore does not match the configured orchestrator")
    changeDelegation(
        contract, source_account, delegation.burner, delegation.implementation,
        expected_previous, delegation.getContract(contract.w3).encode_abi("check"), "Activation",
    )
    delegation.verifyActive(contract.w3)


"""
@brief Clears the source delegation and checks that no code remains on the source
"""
def revoke(contract, source_account, payer, expected_previous):
    Delegate.getImplementation(expected_previous)
    receipt = changeDelegation(
        contract, source_account, payer, Delegate.ZERO_ADDRESS, expected_previous, "0x", "Revocation",
    )
    if contract.w3.eth.get_code(source_account.address) != b"":
        raise ValueError("Revocation mined but the source still has code. Recheck its current delegation.")
    return receipt


"""
@brief Signs and sends a type-4 transaction to install or clear a delegation
@param expected_previous: the delegation code read before beginning the requested change
"""
def changeDelegation(contract, source_account, payer, target, expected_previous, data, action):
    w3 = contract.w3
    Delegate.requireChain(w3)
    source = source_account.address
    if w3.eth.get_code(source) != expected_previous:
        raise ValueError("Source delegation changed during setup")
    source_nonce = settledNonce(w3, source)
    self_funded = payer.address == source
    payer_nonce = source_nonce if self_funded else settledNonce(w3, payer.address)
    if not hasattr(source_account, "sign_authorization"):
        raise ValueError("Install the eth-account version in requirements.txt for EIP-7702")
    authorization = source_account.sign_authorization({
        "chainId": Delegate.CHAIN_ID, "address": target,
        # EIP-7702 processes authorizations after incrementing the outer sender's nonce.
        "nonce": source_nonce + int(self_funded),
    })
    tx = {
        "type": 4,
        "chainId": Delegate.CHAIN_ID,
        "from": payer.address,
        "to": source,
        "nonce": payer_nonce,
        "data": data,
        "authorizationList": [authorization],
        **contract.gasParams(),
    }
    # RPC uses hex quantities, while the local signer takes its signed authorization object.
    rpc_tx = {key: hex(value) if isinstance(value, int) else value for key, value in tx.items()}
    rpc_tx["authorizationList"] = [{
        "chainId": hex(authorization.chain_id), "address": target,
        "nonce": hex(authorization.nonce), "yParity": hex(authorization.y_parity),
        "r": hex(authorization.r), "s": hex(authorization.s),
    }]
    estimate = w3.manager.request_blocking("eth_estimateGas", [rpc_tx])
    estimate = int(estimate, 16) if isinstance(estimate, str) else estimate
    # Arbitrum charges L1 data posting costs out of the gas limit. Leave room for the signed authorization and fee changes.
    tx["gas"] = max(SET_CODE_MIN_GAS, 2 * estimate)
    print("{0} gas limit: {1} (RPC estimate: {2})".format(action, tx["gas"], estimate))
    # Recheck the nonce and indicator immediately before handing the signed transaction to the RPC.
    if w3.eth.get_code(source) != expected_previous or settledNonce(w3, source) != source_nonce:
        raise ValueError("Source changed during authorization. Recheck its current delegation and retry.")
    if not self_funded and settledNonce(w3, payer.address) != payer_nonce:
        raise ValueError("Gas payer nonce changed during authorization. Retry when its transactions have settled.")
    try:
        return contract.broadcastTx(tx, payer.key)
    except Exception as error:
        # EIP-7702 can update the pointer even if the outer call reverts.
        try:
            code = Web3.to_hex(w3.eth.get_code(source))
        except Exception:
            code = "unavailable"
        raise RuntimeError("{0} failed: {1}. Current source code: {2}".format(action, error, code)) from error


"""
@brief Unlocks the OG keystore for setup only and verifies the recovered orchestrator address
"""
def unlockSource(path, address, action, password_file=None):
    encrypted = Path(path).expanduser().read_text()
    if password_file is None:
        password = getpass("Unlock OG keystore to {0}: ".format(action))
    else:
        # Match the direct-mode password file format and preserve spaces in the password.
        password = Path(password_file).expanduser().read_text(encoding="utf-8").rstrip("\n")
    try:
        key = Account.decrypt(encrypted, password)
        account = Account.from_key(key)
    except (ValueError, KeyError, TypeError):
        raise ValueError("Could not unlock the source keystore") from None
    if account.address != address:
        raise ValueError("Source keystore does not match the configured orchestrator")
    return account


def addSourceKeyOptions(command):
    command.add_argument("--source-keystore", required=True, help="Path to the OG encrypted keystore")
    command.add_argument("--source-password-file", help="Path to the OG keystore password file. Prompts when omitted.")
    command.add_argument("--verify-rpc", help="Second Arbitrum One RPC to cross-check code before the OG key signs")
    command.add_argument("--yes", action="store_true", help="Sign without the confirmation prompt")


def showSettings(delegation):
    for name, value in delegation.settings.items():
        if name == "permissions":
            print("optional actions = {0}".format(Delegate.describePermissions(value)))
            continue
        unit = " wei" if name in ("lptFloor", "ethReserve") else ""
        label = "wallet" if name == "burner" else name
        print("{0} = {1}{2}".format(label, value, unit))


"""
@brief Asks the operator to approve a change before the OG key signs it
"""
def confirm(summary, assume_yes):
    print(summary)
    if assume_yes:
        return
    if input("Type yes to sign this with the original key: ").strip().lower() != "yes":
        raise ValueError("Aborted. Nothing was signed with the original key.")


"""
@brief Rechecks the source and delegate code through a second, independent RPC before the OG key signs
"""
def crossCheck(url, source, expected_source_code, implementation=None, expected_runtime=None):
    if url is None:
        return
    w3 = Web3(Web3.HTTPProvider(url))
    Delegate.requireChain(w3)
    if w3.eth.get_code(source) != expected_source_code:
        raise ValueError("The verification RPC reports different code on the source. Do not sign; check both RPCs.")
    if implementation is not None and w3.eth.get_code(implementation) != expected_runtime:
        raise ValueError("The verification RPC reports different delegate code. Do not sign; check both RPCs.")
    print("Verification RPC agrees on the source and delegate code")


### Command line


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("new-burner", help="Create an encrypted wallet keystore").add_argument("path")
    for name in ("authorize", "status"):
        command = commands.add_parser(name)
        command.add_argument("section", help="Orchestrator section in config.ini, e.g. keystore1")
        if name == "authorize":
            addSourceKeyOptions(command)
            command.add_argument("--replace", action="store_true", help="Replace the existing delegation when rotating the wallet")
    command = commands.add_parser("revoke", help="Clear an installed EIP-7702 delegation")
    command.add_argument("section", help="Orchestrator section in config.ini, e.g. keystore1")
    addSourceKeyOptions(command)
    command.add_argument("--relayer-key-file", help="Funded relayer key file. By default the source pays gas.")
    args = parser.parse_args(argv)
    if args.command == "new-burner":
        newBurner(args.path)
        return

    from lib import Contract, State, Util
    orch = State.readOrchSection(args.section)
    Delegate.requireChain(Contract.w3)
    source = Web3.to_checksum_address(orch._source_address)
    code = Contract.w3.eth.get_code(source)
    if args.command == "revoke":
        if not code:
            print("No delegation installed for {0}".format(source))
            return
        crossCheck(args.verify_rpc, source, code)
        confirm("Revoking delegation to {0} for {1}".format(Delegate.getImplementation(code), source), args.yes)
        source_account = unlockSource(args.source_keystore, source, "revoke this delegation", args.source_password_file)
        payer = Delegate.loadRawKey(args.relayer_key_file) if args.relayer_key_file else source_account
        print("Gas payer: {0}".format(payer.address))
        revoke(Contract, source_account, payer, code)
        print("Revocation verified for {0}. The source code is empty.".format(source))
        return

    if orch.mode != "delegated":
        raise ValueError("Set mode = delegated and point keystore at the signing wallet in [{0}]".format(args.section))
    delegation = Contract.getDelegation(orch, Util.unlockWallet(orch))
    showSettings(delegation)
    if args.command == "status":
        delegation.connect(Contract.w3)
    elif code:
        old_implementation = Delegate.getImplementation(code)
        try:
            delegation.verifyImplementation(Contract.w3, old_implementation)
        except ValueError:
            if not args.replace:
                raise ValueError("{0} already delegates to {1}. Use --replace to change it.".format(
                    source, old_implementation)) from None
            print("Replacing delegation to {0}".format(old_implementation))
        else:
            delegation.verifyActive(Contract.w3)

    if args.command == "authorize" and delegation.implementation is None:
        source_account = unlockSource(
            args.source_keystore, source, "authorize this delegate", args.source_password_file,
        )
        if Contract.w3.eth.get_code(source) != code:
            raise ValueError("Source delegation changed during setup")
        implementation = resumeDeployment(Contract.w3, delegation)
        if implementation is None:
            print("Deployed delegate {0}".format(deploy(Contract, delegation)))
        else:
            print("Reusing deployed delegate {0}".format(implementation))
        crossCheck(args.verify_rpc, source, code, delegation.implementation, delegation.expectedRuntime())
        confirm(
            "The original key will delegate {0} to {1} with the settings above. "
            "Wallet {2} pays gas.".format(source, delegation.implementation, delegation.burner.address),
            args.yes,
        )
        activate(Contract, delegation, source_account, code)

    print("Active delegation to {0} verified for {1}".format(delegation.implementation, source))
    burner_eth = Web3.from_wei(Contract.w3.eth.get_balance(delegation.burner.address), 'ether')
    print("Burner gas balance: {0} ETH".format(burner_eth))
    try:
        authorized = Contract.isBonderAuthorized(delegation.settings["lptReceiver"], delegation.source)
        print("LPT receiver authorizes source as bonder: {0}".format(authorized))
    except Exception as error:
        print("Unable to check LPT receiver authorization: {0}".format(error), file=sys.stderr)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, RuntimeError) as error:
        sys.exit(str(error))
