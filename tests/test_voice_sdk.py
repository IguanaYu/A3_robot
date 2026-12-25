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


class GuidanceTests(unittest.TestCase):
    def test_auto_start_respects_manual_switches_and_keeps_sdk(self):
        import app

        settings = dict(APP, robot_address="offline.invalid", deepseek={"api_key": "offline-key"})
        robot_map = {"id": "23", "name": "展厅", "width": 100, "height": 80,
                     "points": [{"name": "门口", "type": "NaviPointType_NAVI_POINT"}]}
        with patch.object(app, "voice", None), patch.object(app, "load_settings", return_value=settings), \
                patch.object(app.VoiceSession, "connect") as connect, patch.object(app.AimDKMap, "read") as read:
            read.return_value = robot_map
            auto = app.VoiceStart(address=settings["robot_address"], map_id="23", automatic=True)
            self.assertTrue(app.connect_voice()["deepseek"]["enabled"])
            app.voice.auth(0)
            app.voice.robot_state("a3", True)
            self.assertFalse(app.start_voice(auto)["connection_only"])
            self.assertTrue(app.disable_guidance()["connection_only"])
            self.assertTrue(app.voice_status()["deepseek"]["enabled"])
            self.assertTrue(app.start_voice(auto)["connection_only"])
            read.assert_called_once()
            app.toggle_chat(app.ChatControl(enabled=False))
            result = app.start_voice(auto.model_copy(update={"automatic": False}))
            self.assertFalse(result["connection_only"])
            self.assertTrue(result["online"])
            self.assertFalse(result["deepseek"]["enabled"])
            connect.assert_called_once()
            app.stop_voice()
            self.assertFalse(app.start_voice(auto)["enabled"])

    def test_wrong_robot_or_changed_map_does_not_enable_motion(self):
        import app

        settings = dict(APP, robot_address="offline.invalid", deepseek=None)
        with patch.object(app, "voice", None), patch.object(app, "load_settings", return_value=settings), \
                patch.object(app.VoiceSession, "connect"), patch.object(app.AimDKMap, "read") as read:
            app.connect_voice()
            with self.assertRaises(app.NavigationError):
                app.start_voice(app.VoiceStart(address="other.invalid", map_id="23", automatic=True))
            read.assert_not_called()
            read.return_value = {"id": "24"}
            with self.assertRaises(app.NavigationError):
                app.start_voice(app.VoiceStart(address="offline.invalid", map_id="23", automatic=True))
            self.assertTrue(app.voice_status()["connection_only"])
            app.stop_voice()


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
                self.assertTrue(app.voice_status()["deepseek"]["enabled"])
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
