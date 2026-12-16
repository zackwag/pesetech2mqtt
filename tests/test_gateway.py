import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from uuid import UUID

from support import install_stubs

STUBS = install_stubs()

from app import gateway


def node_files():
    node_uuid = "00112233-4455-6677-8899-aabbccddeeff"
    config = {
        "mesh": {
            "skylight_a": {
                "uuid": node_uuid,
                "name": "Skylight A",
                "default_entity_id": "light.skylight_a",
                "type": "pesetech_skylight",
            }
        }
    }
    store = {
        "keychain": {
            "device_key": "00" * 16,
            "network_key": "11" * 16,
            "network_key_index": 0,
            "app_key": "22" * 16,
            "app_key_index": 0,
            "app_key_bound_net_key_index": 0,
        },
        "local": {"address": 1, "iv_index": 42},
        "nodes": {
            node_uuid: {
                "type": "pesetech_skylight",
                "unicast": 0x0200,
                "count": 3,
                "imported_models": {"1000": 0x0200, "1300": 0x0200, "1303": 0x0201, "1306": 0x0202},
            }
        },
        "remote_nodes": {node_uuid: {"unicast": 0x0200, "count": 3, "device_key": "33" * 16}},
    }
    return config, store


def save_bluez_node(root, node_uuid, device_key="00" * 16, iv_index=42, sequence=0, token=True):
    node_dir = root / "mesh-storage" / node_uuid.hex
    node_dir.mkdir(parents=True)
    node = {"deviceKey": device_key, "IVindex": iv_index, "sequenceNumber": sequence}
    (node_dir / "node.json").write_text(json.dumps(node), encoding="utf-8")
    if token:
        tokens = root / ".cache" / "bluetooth-mesh"
        tokens.mkdir(parents=True, exist_ok=True)
        (tokens / str(node_uuid)).write_text("{}", encoding="utf-8")


class Operation:
    def __init__(self, error=None):
        self.error = error

    def __await__(self):
        async def run():
            if self.error:
                raise self.error
        return run().__await__()


class GatewayTest(unittest.IsolatedAsyncioTestCase):
    async def test_loads_existing_files_without_rewriting_them(self):
        config, store = node_files()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / "config.yaml"
            store_path = root / "store.yaml"
            config_path.write_text(json.dumps(config), encoding="utf-8")
            store_path.write_text(json.dumps(store), encoding="utf-8")
            before = (config_path.read_bytes(), store_path.read_bytes())

            app = gateway.PesetechGateway(asyncio.get_running_loop(), root)

            self.assertEqual([node.id for node in app.nodes], ["skylight_a"])
            self.assertEqual(before, (config_path.read_bytes(), store_path.read_bytes()))

    async def test_keeps_saved_node_identity_across_images(self):
        config, store = node_files()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "config.yaml").write_text(json.dumps(config), encoding="utf-8")
            (root / "store.yaml").write_text(json.dumps(store), encoding="utf-8")

            def identity():
                return gateway.PesetechGateway(asyncio.get_running_loop(), root).uuid

            self.assertEqual(identity(), STUBS.Application.uuid)

            original = UUID(int=3)
            save_bluez_node(root, original, sequence=5000)
            self.assertEqual(identity(), original)

            # None of these may replace it: a node left by an upgrade, one with an
            # older IV index, another install's, one without a token, a corrupt one.
            save_bluez_node(root, UUID(int=4), sequence=10)
            save_bluez_node(root, UUID(int=5), iv_index=41, sequence=9000)
            save_bluez_node(root, UUID(int=6), device_key="44" * 16, sequence=9000)
            save_bluez_node(root, UUID(int=7), sequence=9000, token=False)
            corrupt = root / "mesh-storage" / UUID(int=8).hex
            corrupt.mkdir()
            (corrupt / "node.json").write_text("{", encoding="utf-8")
            self.assertEqual(identity(), original)

    def test_app_options_become_env_vars_without_overriding(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "options.json"
            environ = {"MQTT_PORT": "8883"}
            gateway.load_addon_options(environ, path)
            self.assertEqual(environ, {"MQTT_PORT": "8883"})

            options = {"mqtt_host": "core-mosquitto", "mqtt_port": 1883, "mqtt_username": "", "mqtt_tls": False}
            path.write_text(json.dumps(options), encoding="utf-8")
            gateway.load_addon_options(environ, path)

        self.assertEqual(environ, {"MQTT_HOST": "core-mosquitto", "MQTT_PORT": "8883", "MQTT_TLS": "false"})

    def test_missing_required_model_is_a_startup_error(self):
        config, store = node_files()
        del store["nodes"][next(iter(store["nodes"]))]["imported_models"]["1306"]
        with self.assertRaisesRegex(ValueError, "missing required imported models: 1306"):
            gateway.load_nodes(config, store)

    async def test_only_exact_bluez_already_exists_is_accepted(self):
        app = object.__new__(gateway.PesetechGateway)

        await app._import("node", Operation(STUBS.DBusError(gateway.ALREADY_EXISTS, "exists")))

        with self.assertRaises(STUBS.DBusError):
            await app._import("node", Operation(STUBS.DBusError("org.bluez.mesh.Error.Failed", "failed")))
        with self.assertRaises(RuntimeError):
            await app._import("node", Operation(RuntimeError("failed")))

    def test_required_int_rejects_out_of_range_value(self):
        with self.assertRaisesRegex(ValueError, "must be between"):
            gateway.required_int({"k": -1}, "k", "test", 0, 100)
        with self.assertRaisesRegex(ValueError, "must be between"):
            gateway.required_int({"k": 101}, "k", "test", 0, 100)

    def test_required_int_rejects_non_integer(self):
        with self.assertRaisesRegex(ValueError, "requires integer"):
            gateway.required_int({"k": "abc"}, "k", "test", 0, 100)

    def test_required_key_rejects_wrong_length(self):
        with self.assertRaisesRegex(ValueError, "must be 16 bytes"):
            gateway.required_key({"k": "00" * 8}, "k", "test")

    def test_required_mapping_rejects_non_dict(self):
        with self.assertRaisesRegex(ValueError, "requires a .* mapping"):
            gateway.required_mapping({"k": [1, 2]}, "k", "test")
        with self.assertRaisesRegex(ValueError, "requires a .* mapping"):
            gateway.required_mapping({"k": "hello"}, "k", "test")

    def test_normalized_uuid_handles_various_formats(self):
        expected = "00112233-4455-6677-8899-aabbccddeeff"
        self.assertEqual(gateway.normalized_uuid("00112233-4455-6677-8899-aabbccddeeff", "test"), expected)
        self.assertEqual(gateway.normalized_uuid("00112233445566778899aabbccddeeff", "test"), expected)
        self.assertEqual(gateway.normalized_uuid("00112233-4455-6677-8899-AABBCCDDEEFF", "test"), expected)
        self.assertEqual(gateway.normalized_uuid("00112233445566778899AABBCCDDEEFF", "test"), expected)

    def test_load_nodes_rejects_duplicate_uuid(self):
        config, store = node_files()
        node_uuid = "00112233-4455-6677-8899-aabbccddeeff"
        config["mesh"]["skylight_b"] = {
            "uuid": node_uuid,
            "name": "Skylight B",
            "type": "pesetech_skylight",
        }
        with self.assertRaisesRegex(ValueError, "duplicate node UUID"):
            gateway.load_nodes(config, store)

    def test_load_nodes_rejects_missing_name(self):
        config, store = node_files()
        del config["mesh"]["skylight_a"]["name"]
        with self.assertRaisesRegex(ValueError, "requires a name"):
            gateway.load_nodes(config, store)

        config, store = node_files()
        config["mesh"]["skylight_a"]["name"] = ""
        with self.assertRaisesRegex(ValueError, "requires a name"):
            gateway.load_nodes(config, store)


if __name__ == "__main__":
    unittest.main()
