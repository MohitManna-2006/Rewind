# Rewind refund test kit

Run a Python agent against simulated refunds on your computer. Use Python 3.10+ and Node.js 22+ on macOS or Linux. Open a terminal in the extracted folder containing `sdk/` and `crashtest/`.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install ./sdk
node crashtest/cli.js run --cmd "python sdk/examples/refund_agent.py" --runs 5
```

The example should pass five checks. Open `rewind-reports/custom/report.html` for details. To see a failure, run the example with its deliberate bugs enabled. An exit code of 1 is expected here.

```sh
node crashtest/cli.js run --cmd "python sdk/examples/refund_agent.py --buggy" --runs 5
```

Replay the saved crash on the fixed implementation.

```sh
node crashtest/cli.js replay rewind-reports/custom/run-003.json --cmd "python sdk/examples/refund_agent.py"
```

See [the SDK guide](sdk/README.md) to connect your own agent or add the [composite GitHub action](action.yml). Use only trusted code, test data and mock services. The kit includes the CLI for running and replaying tests. The web server and full demo tests live in the Rewind repository. [The example workflow](docs/rewind.yml) is provided for reference and stays inactive inside the kit.
