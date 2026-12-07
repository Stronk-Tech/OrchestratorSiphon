#!/usr/bin/env python3
"""Rebuild SiphonDelegate.json with solc 0.8.39."""

import json
from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parent
SOURCE = "SiphonDelegate.sol"
NAME = "SiphonDelegate"
VERSION = "0.8.39"


def main():
    version = subprocess.check_output(["solc", "--version"], text=True)
    if f"Version: {VERSION}+" not in version:
        raise SystemExit(f"Use solc {VERSION} to rebuild the bundled artifact.")
    compiler_input = {
        "language": "Solidity",
        "sources": {SOURCE: {"content": (ROOT / SOURCE).read_text()}},
        "settings": {
            "evmVersion": "paris",
            "optimizer": {"enabled": True, "runs": 200},
            "metadata": {"bytecodeHash": "none"},
            "outputSelection": {"*": {"": ["ast"], "*": ["abi", "evm.bytecode.object", "evm.deployedBytecode"]}},
        },
    }
    output = subprocess.run(
        ["solc", "--standard-json"], input=json.dumps(compiler_input), text=True, capture_output=True, check=True
    )
    result = json.loads(output.stdout)
    for diagnostic in result.get("errors", []):
        if diagnostic["severity"] == "error":
            raise SystemExit(diagnostic["formattedMessage"])
    compiled = result["contracts"][SOURCE][NAME]
    ast = next(node for node in result["sources"][SOURCE]["ast"]["nodes"] if node.get("name") == NAME)
    names = {str(node["id"]): node["name"] for node in ast["nodes"] if node.get("mutability") == "immutable"}
    runtime = compiled["evm"]["deployedBytecode"]
    artifact = {
        "contractName": NAME,
        "compilerVersion": VERSION,
        "abi": compiled["abi"],
        "bytecode": "0x" + compiled["evm"]["bytecode"]["object"],
        "deployedBytecode": "0x" + runtime["object"],
        "immutableReferences": {names[key]: offsets for key, offsets in runtime["immutableReferences"].items()},
    }
    (ROOT / f"{NAME}.json").write_text(json.dumps(artifact, indent=2) + "\n")


if __name__ == "__main__":
    main()
