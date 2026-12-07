# OrchestratorSiphon

In order to protect your Orchestrator keystore file from being compromised, it's vital that no one else ever gets access to it. 

Siphon calls rewards, moves bonded LPT, withdraws fees, and handles commission changes and voting. In delegated mode a funded burner pays for these operations. The original orchestrator keystore stays offline between setup and burner rotations.

> ⚠️ Do not trust anyone with access to your keystore, not even this script! Please take a look through the python source files to verify what the program does. You can search for `source_private_key` to find all locations where the key is accessed. In case of doubts, stick to the official `go-livepeer` binaries.

## Get started
Clone repo to your machine: ```git clone https://github.com/stronk-dev/OrchestratorSiphon.git```

Make sure to modify the config to : ```nano OrchestratorSiphon/config.ini```

> ℹ️ You can also pass any config variable as an environment variable instead. These always take precedence over whatever is in the config.
> You can set an environment variable with `export CONFIGOPTION='VALUE'` on Linux and `set CONFIGOPTION=VALUE` on Windows. The config file shows the names of all corresponding environment variables.

> ℹ️ Besides your RPC provider, the program fetches the list of active Orchestrators from the [Cloud SPE](https://github.com/Cloud-SPE) API once per round, to calculate gas-saving hints for `reward` and `transferBond`. Nothing about your keystore or wallets is sent. Set `source = onchain` (or `off`) in the `[hints]` section to only use your RPC provider.

### Authorize LPT transfers

When the LPT receiver is a separate wallet, it must authorize the orchestrator before Siphon can move bonded stake in either signing mode. Use Livepeer Explorer or submit `setThirdPartyBonderAuthorization(source_address, true)` from `receiver_address_lpt` to the Arbitrum One BondingManager at `0x35Bcf3c30594191d53231E4FF333E8A770453e40`. Siphon skips bond transfers and logs the required call until this authorization is in place. See the [Livepeer upgrade announcement](https://forum.livepeer.org/t/upcoming-breaking-protocol-change-third-party-bonding-will-require-authorization/3401/2).

## Run with a burner on Arbitrum One

Set up the signing wallet in the existing `[keystore1]` section on your trusted machine. Keep `source_address` as the original orchestrator address and leave the receivers set to your intended payout wallets. Set `lpt_minval`, `eth_minval`, `withdraw_to_receiver`, and the `delegate_*` options before authorization because the delegate enforces those settings on-chain. `lpt_minval` must be above 0 in delegated mode.

The signing wallet can always call reward, transfer bonded stake above `lpt_minval`, withdraw fees, send ETH above `eth_minval`, and send liquid LPT. These actions only pay the receivers fixed in the delegate. A leaked signing wallet can time them, for example claiming earnings early in a round, but cannot redirect funds.

The wallet chooses the outcome only for commission changes and votes. Each has its own switch in `[features]`. Turn off what you do not use:

| Option | Default | Allows the signing wallet to |
| --- | --- | --- |
| `delegate_commission` | `true` | Change reward cut and fee share. Changes apply immediately. |
| `delegate_treasury_votes` | `true` | Vote on treasury proposals. A cast vote cannot be changed. |
| `delegate_poll_votes` | `true` | Vote on LIP polls. |

With an option disabled, make that change from the original key or another tool.

Set `sweep_lpt = true` to also send liquid (unbonded) LPT held by the orchestrator to the LPT receiver once it exceeds `lpt_threshold`. This works in both modes and is off by default, because LPT kept in the orchestrator wallet is often meant to be bonded later. To change an option later, re-authorize with `--replace`.

Use an existing encrypted wallet keystore or create one:

```sh
python3 SiphonSetup.py new-burner /path/to/siphon-wallet.json
```

Fund the signing wallet with Arbitrum One ETH. Configure its keystore and password using the existing options:

```ini
[keystore1]
mode = delegated
keystore = /path/to/siphon-wallet.json
password = /path/to/siphon-wallet-password
source_address = 0xORIGINAL_ORCHESTRATOR_ADDRESS
receiver_address_eth = 0xETH_RECEIVER
receiver_address_lpt = 0xLPT_RECEIVER
```

Stop the old Siphon process and let pending transactions clear. Run the following on the trusted machine with the original orchestrator keystore:

```sh
python3 SiphonSetup.py authorize keystore1 \
  --source-keystore /path/to/original-keystore.json \
  --source-password-file /path/to/original-password
```

Omit `--source-password-file` to enter the original password at the prompt. Before the original key signs, setup prints the delegate address and settings and asks you to type `yes`. Pass `--yes` to skip the prompt in scripts. Pass `--verify-rpc URL` with a second Arbitrum One RPC from a different provider to check the source and delegate code there before signing. This protects against a single RPC reporting false code or addresses. SiphonSetup unlocks the original key, deploys and verifies the delegate using the configured signing wallet, then uses that wallet to submit the authorization signed by the original key. The original key signs for its current nonce, so other transactions from that account can invalidate an authorization before it mines.

Put the signing wallet's keystore and password on the Siphon host using the same config fields. Keep the original orchestrator keystore and password on the trusted machine. Siphon discovers the installed implementation from the orchestrator address and checks its bytecode and settings at startup. A section without a `mode` runs in direct mode.

```sh
python3 SiphonSetup.py status keystore1
python3 OrchestratorSiphon.py
```

The status command checks the installed delegation, burner balance, and whether the LPT receiver authorized the **orchestrator** as a bonder. Use one sending process per burner. A changed delegation stops Siphon from sending for that orchestrator.

The burner pays for Siphon transactions. The source ETH reserve can pay for other Livepeer transactions and a source-funded revoke. Size it for those uses, or use a funded relayer for revocation. `burner_eth_warn` tracks burner gas separately from `eth_warn`, which tracks the source.

Both `transferBond` and `withdrawFees` can settle a round's earnings. A bond transfer can also settle the receiver's earnings. Claiming before all tickets are redeemed can miss the stake-proportional share of later fees. The transcoder's commission and its fees on prior cumulative rewards can carry forward separately. Rewarding first preserves the current round's reward but does not prevent this fee timing effect.

The delegate accepts the poll runtime bytecode used by Livepeer's current polls. If Livepeer changes the poll factory but keeps the same runtime bytecode, update Siphon's poll discovery address. A new poll runtime needs an updated delegate, a redeploy, and a fresh OG authorization.

`SIPHON_WITHDRAW_TO_RECEIVER=false` and `SIPHON_CLEAR_PASSWORD=false` now disable their respective options in either mode.

### Rotate a burner

Stop the running Siphon. Create and fund a new signing wallet and update `keystore` and `password` in the same section. On the trusted machine, repeat `authorize` with the original keystore and add `--replace`. Restart Siphon with the new wallet config after authorization. Changing a receiver, floor, reserve, or fee routing follows the same setup flow.

The burner can call every Siphon operation, including commission changes and votes. Rotation removes the old burner’s access when the new delegation is installed. Votes or rate changes it submitted before rotation can already have taken effect. The original private key retains authority to replace the delegation.

### Revoke a delegation

If the burner is compromised, stop Siphon and revoke from the trusted machine with the OG keystore:

```sh
python3 SiphonSetup.py revoke keystore1 --source-keystore /path/to/original-keystore.json
```

By default the source pays gas. If it has insufficient ETH, pass `--relayer-key-file /path/to/funded-relayer.key` for a separate funded Arbitrum One account. The relayer key file contains a raw private key (32 bytes or hex) and must be owner-only. Pass `--source-password-file` to read the original keystore password from a file instead of the terminal. The command checks that the source code is empty after mining. It can be run again to check an attempted revoke after a timeout. Install a new delegate before restarting Siphon in delegated mode.

### Build and test the delegate

`contracts/SiphonDelegate.json` is the bundled deployment artifact. Rebuild it with `python3 contracts/build_siphon_delegate.py` and solc 0.8.39.

Run the Solidity tests with `forge test`. For the signed Python integration tests, run `anvil --chain-id 42161 --hardfork prague` on localhost and then:

```sh
SIPHON_TEST_ANVIL_RPC=http://127.0.0.1:8545 python3 -m unittest test_delegated test_fees test_hints
```

The fork tests use an Arbitrum archive RPC. Run each group at its fixture block:

| Test filter | Arbitrum block |
| --- | ---: |
| `^testPreRewardFork` | `530959090` |
| `^testOperatingFork` | `531123440` |
| `^testTreasuryFork` | `525610889` |

```sh
forge test --fork-url "$ARBITRUM_RPC_URL" --fork-block-number 531123440 --match-test '^testOperatingFork'
```

## Dependencies

Choose the install path that matches your host. If you ever see the warning 

```
RequestsDependencyWarning: urllib3 (2.4.0) or chardet (4.0.0) doesn't match a supported version!
```

use the commands below for your setup to check and refresh the dependency versions.

### Virtualenv (recommended)

```
cd OrchestratorSiphon
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

`requirements.txt` pins every package with hashes, and pip rejects files that do not match. The loose version ranges are in `requirements.in`. To update the pins, run the `uv pip compile` command at the top of `requirements.txt`. Install from the pinned file on the machine that runs `SiphonSetup.py`, because that process decrypts the original key.

To troubleshoot the warning inside this environment:

```
pip show web3 requests urllib3
pip install --upgrade "requests>=2.31" "urllib3>=2.0" web3
```

When running manually or via `systemd`, point to `.venv/bin/python3` (e.g. `ExecStart=/path/to/OrchestratorSiphon/.venv/bin/python3 -u ...`).

### System interpreter with pip (`--user`)

```
python3 -m pip install --user -r requirements.txt
```

If the warning appears:

```
python3 -m pip show web3 requests urllib3
python3 -m pip install --user --upgrade "requests>=2.31" "urllib3>=2.0" web3
```

On Ubuntu 24.04+ you can replace `--user` with `--break-system-packages` when the service runs under a dedicated user.

### System interpreter with distro packages (apt-managed)

If you prefer to keep `requests`/`urllib3` on the distro-supported versions, or need to roll back after a pip upgrade, run:

```
sudo python3 -m pip uninstall urllib3
sudo python3 -m pip uninstall requests
sudo apt-get install --reinstall python3-urllib3 python3-requests
```

After reinstalling, either stay on the distro combo or move the rest of the Python stack into a virtualenv to avoid future mismatches. Always rerun `python3 -m pip show web3 requests urllib3` (or the virtualenv equivalent) to confirm versions, then restart `orchSiphon.service` so systemd picks up the new environment.

Run the script manually to test if it works:
```
python3 OrchestratorSiphon/OrchestratorSiphon.py
```

## Run in screen
If you don't want to store the password to your keystore next tot the keystore file itself, the recommend way to running the script is something like `screen`. This allows you to set the password field empty in the config, type in the password when the script asks for it and then detach the terminal so it keeps running in the background.

Start a new `screen` session: ```screen -S orchSiphon```

Run the script: ```python3 OrchestratorSiphon/OrchestratorSiphon.py```

Now enter the password to the keystore file when asked. Then enter `0` to launch the siphon. Now you can de-attach the `screen` session with:  ```<Ctrl + A>, then press <d>```

> ⚠️ Although screen can in theory keep running indefinitely, if the process stops for any reason like a reboot of the system it will not come back up. So be sure to also enable Vires' [Telegram bot](https://github.com/0xVires/web3-livepeer-bot) to get notified if the node is not calling rewards.

You can list `screen` sessions which are running with ```screen -ls```. To re-attach use ```screen -r orchSiphon```

Now you can view the logs, enter [interactive mode](https://github.com/stronk-dev/OrchestratorSiphon?tab=readme-ov-file#interactive-mode) or exit the script as usual using `<CTRL + c>`

## Systemd script
Example systemd script (modify paths):
```sudo nano /etc/systemd/system/orchSiphon.service```

```
[Unit]
Description=LPT bond transfer
After=multi-user.target

[Service]
Type=simple
Restart=always
WorkingDirectory=/path/to/OrchestratorSiphon
ExecStart=/usr/bin/python3 -u /path/to/OrchestratorSiphon/OrchestratorSiphon.py

[Install]
WantedBy=multi-user.target
```

Save service file and enable the service:

```
systemctl daemon-reload
systemctl enable --now orchSiphon.service
```

Check logs: ```journalctl -u orchSiphon.service -n 500 -f```

# Interactive mode

If no password file is given, the script will ask the user to input the password to the keystore. You can also switch to interactive mode by sending a 'SIGQUIT' (`<CTRL + \>`) or 'SIGTSTP' (`<CTRL + z>`) signal to the script.

If you want to launch the program in interactive mode exclusively - for example if the script is already running in the background - you can add the one of '--interactive', '-it', '-i' as a launch paramater: ```python3 OrchestratorSiphon/OrchestratorSiphon.py --interactive```

Interactive mode allows you to do more stuff, like voting on proposals or setting a new service URI.
