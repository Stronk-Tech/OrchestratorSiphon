"""Signed EIP-7702 integration tests. Run against a throwaway local Anvil chain."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.parse import urlparse

from eth_account import Account
from web3.exceptions import ContractLogicError

from lib.Delegate import Delegation
from SiphonSetup import activate, crossCheck, deploy, main, revoke


RPC = os.getenv("SIPHON_TEST_ANVIL_RPC")


@unittest.skipUnless(RPC, "Set SIPHON_TEST_ANVIL_RPC to a throwaway local Anvil with chain ID 42161")
class DelegationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if urlparse(RPC).hostname not in ("localhost", "127.0.0.1", "::1"):
            raise ValueError("Integration tests require a loopback Anvil RPC")
        # Contract connects at import time. Point it at Anvil before importing it.
        from lib import State
        previous_rpc = State.L2_RPC_PROVIDER
        cls.addClassCleanup(setattr, State, "L2_RPC_PROVIDER", previous_rpc)
        State.L2_RPC_PROVIDER = RPC
        from lib import Contract
        from web3 import Web3

        cls.contract = Contract
        cls.original_w3 = Contract.w3
        cls.w3 = Contract.w3 = Web3(Web3.HTTPProvider(RPC))
        if not cls.w3.client_version.lower().startswith("anvil") or cls.w3.eth.chain_id != 42161:
            raise ValueError("Integration tests require a local Anvil chain with ID 42161")

    @classmethod
    def tearDownClass(cls):
        cls.contract.w3 = cls.original_w3

    def setUp(self):
        self.source = Account.create()
        self.burner = Account.create()
        self.receiver = Account.create().address
        self.reserve = 10**16
        self.w3.manager.request_blocking("anvil_setBalance", [self.source.address, hex(self.reserve + 100)])
        self.fund(self.burner)
        self.orchestrators = self.contract.State.orchestrators
        self.addCleanup(setattr, self.contract.State, "orchestrators", self.orchestrators)

    def fund(self, account):
        self.w3.manager.request_blocking("anvil_setBalance", [account.address, hex(10**18)])

    def make_delegate(self, burner, permissions=7):
        return Delegation(
            self.source.address, burner, self.receiver, self.receiver, 10**18, self.reserve, True, permissions,
        )

    def test_rejects_zero_floor_and_unknown_permissions(self):
        with self.assertRaisesRegex(ValueError, "lpt_minval"):
            Delegation(self.source.address, self.burner, self.receiver, self.receiver, 0, self.reserve, True, 0)
        with self.assertRaisesRegex(ValueError, "permission"):
            self.make_delegate(self.burner, 8)

    def test_liquid_lpt_sweep_through_delegate(self):
        artifact = Path(__file__).resolve().parent / "out" / "SiphonDelegate.t.sol" / "MockToken.json"
        if not artifact.exists():
            self.skipTest("Run forge build first for the mock LPT token")
        token = self.contract.token_contract
        mock_abi = json.loads(artifact.read_text())
        self.w3.manager.request_blocking("anvil_setCode", [token.address, mock_abi["deployedBytecode"]["object"]])
        mint = self.w3.eth.contract(address=token.address, abi=mock_abi["abi"]).functions.mint(self.source.address, 5 * 10**18)
        mint.transact({"from": self.w3.eth.accounts[0]})
        delegation = self.make_delegate(self.burner, 0)
        deploy(self.contract, delegation)
        activate(self.contract, delegation, self.source, b"")
        self.contract.State.orchestrators = [SimpleNamespace(
            delegation=delegation, source_address=self.source.address, source_checksum_address=self.source.address,
            receiver_checksum_address_LPT=self.receiver,
        )]
        self.contract.doSendLpt(0)
        self.assertEqual(token.functions.balanceOf(self.source.address).call(), 0)
        self.assertEqual(token.functions.balanceOf(self.receiver).call(), 5 * 10**18)

    def test_disabled_feature_fails_before_sending(self):
        delegation = self.make_delegate(self.burner, 0)
        deploy(self.contract, delegation)
        activate(self.contract, delegation, self.source, b"")
        self.contract.State.orchestrators = [SimpleNamespace(delegation=delegation)]
        nonce = self.w3.eth.get_transaction_count(self.burner.address)
        for method, args in (("transcoder", (1, 1)), ("castVote", (1, 1)), ("voteOnPoll", (self.receiver, 0))):
            with self.assertRaisesRegex(ValueError, "does not allow"):
                self.contract.sendAction(0, None, method, *args)
        self.assertEqual(self.w3.eth.get_transaction_count(self.burner.address), nonce)
        # The on-chain policy matches the configured one, so a mismatch is caught at startup.
        with self.assertRaises(ValueError):
            self.make_delegate(self.burner, 1).verifyImplementation(self.w3, delegation.implementation)

    def test_setup_burner_only_runtime_and_rotation(self):
        first = self.make_delegate(self.burner)
        deploy(self.contract, first)
        self.assertEqual(self.w3.eth.get_code(self.source.address), b"")
        activate(self.contract, first, self.source, b"")
        first_code = self.w3.eth.get_code(self.source.address)
        self.contract.State.orchestrators = [SimpleNamespace(delegation=first)]
        receipt = self.contract.sendAction(0, None, "sendEth")
        transaction = self.w3.eth.get_transaction(receipt["transactionHash"])
        self.assertEqual(transaction["type"], 2)
        self.assertEqual(transaction["from"], self.burner.address)
        self.assertEqual(transaction["to"], self.source.address)
        self.assertEqual(self.w3.eth.get_balance(self.source.address), self.reserve)
        self.assertEqual(self.w3.eth.get_balance(self.receiver), 100)

        next_burner = Account.create()
        self.fund(next_burner)
        second = self.make_delegate(next_burner)
        deploy(self.contract, second)
        with self.assertRaises(ValueError):
            activate(self.contract, second, self.source, b"")
        activate(self.contract, second, self.source, first_code)
        with self.assertRaises(ValueError):
            self.contract.sendAction(0, None, "sendEth")
        with self.assertRaises(ContractLogicError):
            second.getContract(self.w3).functions.check().call({"from": self.burner.address})

    def test_verify_implementation_rejects_mismatched_policy(self):
        delegation = self.make_delegate(self.burner)
        implementation = deploy(self.contract, delegation)
        wrong_config = self.make_delegate(self.burner)
        wrong_config.settings["lptFloor"] += 1
        with self.assertRaises(ValueError):
            wrong_config.verifyImplementation(self.w3, implementation)

    def assert_revoked(self, payer):
        delegation = self.make_delegate(self.burner)
        deploy(self.contract, delegation)
        activate(self.contract, delegation, self.source, b"")
        code = self.w3.eth.get_code(self.source.address)
        self.assertTrue(code.startswith(bytes.fromhex("ef0100")))
        source_nonce = self.w3.eth.get_transaction_count(self.source.address)

        receipt = revoke(self.contract, self.source, payer, code)
        transaction = self.w3.eth.get_transaction(receipt["transactionHash"])
        self.assertEqual(transaction["type"], 4)
        self.assertEqual(transaction["from"], payer.address)
        self.assertEqual(self.w3.eth.get_code(self.source.address), b"")
        increment = 2 if payer.address == self.source.address else 1
        self.assertEqual(self.w3.eth.get_transaction_count(self.source.address), source_nonce + increment)
        with self.assertRaises(ValueError):
            delegation.ensureActive(self.w3)

    def test_self_funded_revoke_clears_code(self):
        self.assert_revoked(self.source)

    def test_relayer_funded_revoke_clears_code(self):
        relayer = Account.create()
        self.fund(relayer)
        self.assert_revoked(relayer)

    def test_separate_bond_receiver_requires_authorization_in_both_modes(self):
        for delegation in (None, self.make_delegate(self.burner)):
            self.contract.State.orchestrators = [SimpleNamespace(
                source_checksum_address=self.source.address,
                receiver_checksum_address_LPT=self.receiver,
                delegation=delegation,
            )]
            with (
                mock.patch.object(self.contract, "isBonderAuthorized", return_value=False) as authorized,
                mock.patch.object(self.contract.Util, "log") as log,
            ):
                self.assertFalse(self.contract.canTransferBondToReceiver(0))
                authorized.assert_called_once_with(self.receiver, self.source.address)
                message = log.call_args.args[0]
                self.assertIn(self.receiver, message)
                self.assertIn("setThirdPartyBonderAuthorization({}, true)".format(self.source.address), message)

    def test_setup_uses_configured_wallet_and_og_password_file(self):
        state = self.contract.State
        with TemporaryDirectory() as directory:
            root = Path(directory)
            wallet_file = root / "wallet.json"
            source_file = root / "orchestrator.json"
            wallet_password = root / "wallet-password"
            source_password = root / "source-password"
            for account, keystore, pw_file, password in (
                (self.burner, wallet_file, wallet_password, "wallet test password"),
                (self.source, source_file, source_password, " source test password "),
            ):
                keystore.write_text(json.dumps(Account.encrypt(account.key, password, kdf="pbkdf2", iterations=1000)))
                pw_file.write_bytes((password + "\r\n").encode())

            orch = state.OrchConf(
                str(wallet_file), str(wallet_password), self.source.address, self.receiver, self.receiver, "delegated",
            )
            source_args = ["--source-keystore", str(source_file), "--source-password-file", str(source_password), "--yes"]
            interactive_args = source_args[:-1]
            with (
                mock.patch.object(state, "readOrchSection", return_value=orch),
                mock.patch.object(self.contract, "isBonderAuthorized", return_value=True),
                mock.patch("SiphonSetup.getpass", side_effect=AssertionError("setup prompted despite the password file")),
                mock.patch("lib.Util.getpass", side_effect=AssertionError("runtime wallet prompted despite the password file")),
            ):
                broadcast = self.contract.broadcastTx

                def rejectActivation(tx, key):
                    if tx.get("type") == 4:
                        raise ValueError("intrinsic gas too low")
                    return broadcast(tx, key)

                with mock.patch.object(self.contract, "broadcastTx", side_effect=rejectActivation):
                    with self.assertRaisesRegex(RuntimeError, "intrinsic gas too low"):
                        main(["authorize", "keystore1", *source_args])
                self.assertEqual(self.w3.eth.get_transaction_count(self.burner.address), 1)
                self.assertEqual(self.w3.eth.get_code(self.source.address), b"")

                request = self.w3.manager.request_blocking

                def underestimateActivation(method, params, *args, **kwargs):
                    if method == "eth_estimateGas" and params[0].get("type") == "0x4":
                        return "0x5208"  # Below the intrinsic gas for a set-code transaction.
                    return request(method, params, *args, **kwargs)

                with mock.patch.object(self.w3.manager, "request_blocking", side_effect=underestimateActivation):
                    main(["authorize", "keystore1", *source_args])
                self.assertEqual(self.w3.eth.get_transaction_count(self.burner.address), 2)
                code = self.w3.eth.get_code(self.source.address)
                self.assertTrue(code.startswith(bytes.fromhex("ef0100")))
                wallet_nonce = self.w3.eth.get_transaction_count(self.burner.address)
                main(["status", "keystore1"])
                main(["authorize", "keystore1", *source_args])
                self.assertEqual(self.w3.eth.get_transaction_count(self.burner.address), wallet_nonce)
                # Without --yes the OG key only signs after the operator types yes.
                with mock.patch("builtins.input", return_value="no"):
                    with self.assertRaisesRegex(ValueError, "Aborted"):
                        main(["revoke", "keystore1", *interactive_args])
                self.assertTrue(self.w3.eth.get_code(self.source.address).startswith(bytes.fromhex("ef0100")))
                # A second RPC must agree on the source code before the OG key signs.
                with self.assertRaisesRegex(ValueError, "verification RPC"):
                    crossCheck(RPC, self.source.address, b"")
                with mock.patch("builtins.input", return_value="yes"):
                    main(["revoke", "keystore1", *interactive_args, "--verify-rpc", RPC])
                self.assertEqual(self.w3.eth.get_code(self.source.address), b"")
                main(["authorize", "keystore1", *source_args, "--verify-rpc", RPC])
                self.assertTrue(self.w3.eth.get_code(self.source.address).startswith(bytes.fromhex("ef0100")))
                main(["revoke", "keystore1", *source_args])
                self.assertEqual(self.w3.eth.get_code(self.source.address), b"")
