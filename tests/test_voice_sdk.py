"""Run the training SDK router offline, without opening a WebSocket or contacting a robot."""

import json
import unittest
from queue import Queue
from unittest.mock import Mock, patch

from voice import load_settings

try:
    from linksoul_agentsdk import AgentSdk
    from linksoul_agentsdk.client.message_router import MessageRouter
    from linksoul_agentsdk.mgr.response_mgr import AgentSdkResponseMgr
except ImportError:
    AgentSdk = None


APP = {"app_id": "offline-app", "app_key": "offline-key", "app_secret": "offline-secret"}


class SettingsTests(unittest.TestCase):
    def test_chat_needs_only_app_credentials(self):
        path = Mock()
        path.read_text.return_value = json.dumps(APP)
        settings = load_settings(path)
        self.assertEqual(settings["app_id"], APP["app_id"])
        self.assertNotIn("agent_id", settings)


@unittest.skipIf(AgentSdk is None, "Install the training AgentSDK wheel for router tests")
class TrainingSdkTests(unittest.TestCase):
    def test_web_debug_uses_reported_id_and_original_response(self):
        import app

        settings = dict(APP, agent_id="old-id", robot_address="offline.invalid",
                        deepseek={"api_key": "offline-key"})
        with patch.object(app, "voice", None), patch.object(app, "load_settings", return_value=settings), \
                patch.object(AgentSdk, "initialize"), patch.object(app.DeepSeekClient, "chat", return_value="我是 A3。"):
            app.connect_voice()
            try:
                sdk = app.voice.sdk
                sdk.on_auth_state(0, "ok")
                app.toggle_chat(app.ChatControl(enabled=True))
                frames = Queue()
                wire = Mock()
                wire.send_text.side_effect = lambda agent, event, data, log: frames.put(json.loads(data))
                self.addCleanup(AgentSdkResponseMgr.remove_by_linksky_client, wire)
                router = MessageRouter(sdk, wire)
                source = {"agentId": "web-debug", "robotCid": "web-client"}
                router.dispatch(dict(source, type="agentsdk.robot_state.sync", state="online",
                                     callbackType="asr2llm"))
                router.dispatch(dict(source, type="agentsdk.asr_request.text",
                                     eventId="web-intro", text="做个自我介绍吧"))
                self.assertTrue(app.voice_status()["online"])
                result = [frames.get(timeout=2) for _ in range(4)]
                self.assertEqual([frame["type"] for frame in result], [
                    "agentsdk.xlm_response.interrupt", "agentsdk.llm_response.item.delta",
                    "agentsdk.llm_response.item.done", "agentsdk.llm_response.done"])
                self.assertEqual(result[1]["text"], "我是 A3。")
                for frame in result:
                    self.assertEqual(frame["agentId"], source["agentId"])
                    self.assertEqual(frame["robotCid"], source["robotCid"])
                    self.assertEqual(frame["eventId"], "web-intro")
            finally:
                app.stop_voice()
