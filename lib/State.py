# All classes and variables we want to share across files
# Also parses the config on initialisation
import configparser #< Parse the .ini file
import os #< Used to get environment variables & for resolving relative file paths
from decimal import Decimal


### Export path to be able to resolve the JSON and ini files correctly


# Determine root directory
SIPHON_ROOT = os.path.dirname(os.path.abspath(__file__))
# Remove subdir which venv's can add
if SIPHON_ROOT.endswith("/lib"):
    SIPHON_ROOT = os.path.dirname(SIPHON_ROOT)


### Config & Variables


# Turn config options into a nice object to work with later
class OrchConf:
  def __init__(self, key, pw, pub, eth_target, lpt_target, mode="direct"):
    self._wallet_path = key
    self._wallet_password = pw
    self._source_address = pub
    self._target_address_eth = eth_target
    self._target_address_lpt = lpt_target
    self.mode = mode

# Load config file
config = configparser.ConfigParser()
config.read(os.path.join(SIPHON_ROOT, 'config.ini'))

"""
@brief Reads the wallet and Orchestrator settings in an ini section
"""
def readOrchSection(section):
    settings = config[section]
    mode = settings.get("mode", "direct").strip().lower()
    if mode not in ("direct", "delegated"):
        raise ValueError("{0}: mode must be direct or delegated".format(section))
    return OrchConf(
        settings.get("keystore", ""),
        settings.get("password", ""),
        settings["source_address"],
        settings["receiver_address_eth"],
        settings["receiver_address_lpt"],
        mode,
    )


# For each keystore section, create a OrchConf object
KEYSTORE_CONFIGS = []
orch_sections = [section for section in config.sections() if section.startswith("keystore")]
# If there's no environment variable set, read keystore config from .ini file
if os.getenv('KEYSTORE', "") == "":
    KEYSTORE_CONFIGS = [readOrchSection(section) for section in orch_sections]
else:
    if any(config[section].get("mode", "direct").strip().lower() == "delegated" for section in orch_sections):
        raise ValueError("Unset the legacy KEYSTORE environment override when using a delegated config section")
    # Else ignore keystore config - read all data from environment variables
    keystores = os.getenv('SIPHON_KEYSTORES', "")
    passwords = os.getenv('SIPHON_PASSWORDS', "")
    source_adresses = os.getenv('SIPHON_SOURCES', "")
    receiver_addresses_eth = os.getenv('SIPHON_TARGETS_ETH', "")
    receiver_addresses_lpt = os.getenv('SIPHON_TARGETS_LPT', "")
    for keystore, password, source_adress, receiver_address_eth, receiver_address_lpt in zip(keystores, passwords, source_adresses, receiver_addresses_eth, receiver_addresses_lpt):
            KEYSTORE_CONFIGS.append(
                OrchConf(
                    keystore,
                    password,
                    source_adress,
                    receiver_address_eth,
                    receiver_address_lpt
                )
            )
sources = [orch._source_address.lower() for orch in KEYSTORE_CONFIGS]
if any(orch.mode == "delegated" for orch in KEYSTORE_CONFIGS) and len(set(sources)) != len(sources):
    raise ValueError("Configure each orchestrator source only once")

"""
@brief Parses an optional boolean environment override using the same values as the ini file
"""
def readBoolean(section, name, env, fallback=None):
    value = os.getenv(env)
    if value is None:
        if fallback is not None:
            return config.getboolean(section, name, fallback=fallback)
        return config.getboolean(section, name)
    try:
        return configparser.ConfigParser.BOOLEAN_STATES[value.strip().lower()]
    except KeyError:
        raise ValueError("{0} must be a boolean".format(env)) from None


# Features
WITHDRAW_TO_RECEIVER = readBoolean('features', 'withdraw_to_receiver', 'SIPHON_WITHDRAW_TO_RECEIVER')
CLEAR_PASSWORD = readBoolean('features', 'clear_password', 'SIPHON_CLEAR_PASSWORD')
SWEEP_LPT = readBoolean('features', 'sweep_lpt', 'SIPHON_SWEEP_LPT', False)
# Optional actions the delegated wallet may perform. These are fixed in the delegate at authorization.
DELEGATE_COMMISSION = readBoolean('features', 'delegate_commission', 'SIPHON_DELEGATE_COMMISSION', True)
DELEGATE_TREASURY_VOTES = readBoolean('features', 'delegate_treasury_votes', 'SIPHON_DELEGATE_TREASURY_VOTES', True)
DELEGATE_POLL_VOTES = readBoolean('features', 'delegate_poll_votes', 'SIPHON_DELEGATE_POLL_VOTES', True)
# Thresholds
LPT_THRESHOLD = float(os.getenv('SIPHON_LPT_THRESHOLD', config['thresholds']['lpt_threshold']))
ETH_THRESHOLD = float(os.getenv('SIPHON_ETH_THRESHOLD', config['thresholds']['eth_threshold']))
ETH_MINVAL = Decimal(os.getenv('SIPHON_ETH_MINVAL', config['thresholds']['eth_minval']))
ETH_WARN = float(os.getenv('SIPHON_ETH_WARN', config['thresholds']['eth_warn']))
BURNER_ETH_WARN = Decimal(os.getenv('SIPHON_BURNER_ETH_WARN', config.get('thresholds', 'burner_eth_warn', fallback='0.001')))
LPT_MINVAL = Decimal(os.getenv('SIPHON_LPT_MINVAL', config['thresholds']['lpt_minval']))
# Timers
WAIT_TIME_ROUND_REFRESH = float(os.getenv('SIPHON_CACHE_ROUNDS', config['timers']['cache_round_refresh']))
WAIT_TIME_LPT_REFRESH = float(os.getenv('SIPHNO_CACHE_LPT', config['timers']['cache_pending_lpt']))
WAIT_TIME_ETH_REFRESH = float(os.getenv('SIPHNO_CACHE_ETH', config['timers']['cache_pending_eth']))
WAIT_TIME_IDLE = float(os.getenv('SIPHNO_WAIT_IDLE', config['timers']['wait_idle']))
# Gas
GAS_MAX_FEE_GWEI = float(os.getenv('SIPHON_GAS_MAX_FEE', config.get('gas', 'max_fee_gwei', fallback='2')))
GAS_HEADROOM = float(os.getenv('SIPHON_GAS_HEADROOM', config.get('gas', 'headroom', fallback='2')))
# Hints
HINT_SOURCE = os.getenv('SIPHON_HINT_SOURCE', config.get('hints', 'source', fallback='cloudspe')).strip().lower()
HINT_API_URL = os.getenv('SIPHON_HINT_API', config.get('hints', 'api_url', fallback='https://livepeer-network-api.cloudspe.com/api/v1/orchestrators'))
# RPC
L2_RPC_PROVIDER = os.getenv('SIPHON_RPC_L2', config['rpc']['l2'])
# Other
LOG_VERBOSITY = int(os.getenv('SIPHON_VERBOSITY', config['other']['verbosity']))
LOG_TIMESTAMPED = bool(os.getenv('SIPHON_TIMESTAMPED', config.getboolean('other', 'log_timestamped')))
LOCK_INTERACTIVE = bool = False  # Tracks if the program is locked into interactive mode

# Internal globals
previous_round_refresh = 0
current_round_num = 0
current_round_is_locked = False
current_time = 0
orchestrators = []
require_user_input = False
