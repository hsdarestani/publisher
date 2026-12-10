"""Package the transport-independent parts of the pinned TaskService connector."""
import hashlib
from pathlib import Path
import shutil
import sys

CONNECTOR_SHA256 = "9c3736563fff22c514fd292fe55353c8d89adf935a93ffbbd6cda536f8e8f057"


def build(connector, directory):
    source = connector.read_bytes()
    if hashlib.sha256(source).hexdigest() != CONNECTOR_SHA256:
        raise ValueError("Unexpected TaskService Relay connector source")
    common, node_server = source.decode().split("export async function serveRelay() {", 1)
    common = common[common.index("// A complete one-page PDF."):]
    acl = node_server.split("    const permitted = ", 1)[1].split("    if (operation === 'list') {", 1)[0].rstrip()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "relay-core.mjs").write_text(
        "// Built from the pinned TaskService v2/samples/ErpConnector/relay.mjs.\n"
        "import { createHmac, timingSafeEqual } from 'node:crypto';\n"
        "import { Buffer } from 'node:buffer';\n\n"
        + common
        + "function permittedDocuments(binding, claims) {\n  return " + acl + "\n}\n\n"
        "export { path, pdf, readClaims, permittedDocuments };\n",
        encoding="utf-8",
    )
    shutil.copyfile(Path(__file__).with_name("relay-worker.mjs"), directory / "relay-worker.mjs")


if __name__ == "__main__":
    build(Path(sys.argv[1]), Path(sys.argv[2]))
