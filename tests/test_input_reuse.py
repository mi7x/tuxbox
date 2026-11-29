import unittest
from unittest.mock import AsyncMock, Mock, patch

from evdev import ecodes as e

from tuxbox.config_loader import (
    BUTTON_CODES, Profile, create_button_mapping, get_capabilities_from_mapping,
    parse_action, set_ctrl_key,
)
from tuxbox.device_usb import TuxBoxUSB
from tuxbox.window_monitor import WindowInfo


class FakeUInput:
    def __init__(self, capabilities, **kwargs):
        self.capabilities = capabilities
        self.pressed = set()
        self.events = []
        self.device = Mock(active_keys=lambda: sorted(self.pressed))
        self.close = Mock()

    def write(self, event_type, code, value):
        self.events.append((event_type, code, value))
        if event_type == e.EV_KEY:
            if value == 1:
                self.pressed.add(code)
            elif value == 0:
                self.pressed.discard(code)

    def syn(self):
        self.events.append((e.EV_SYN, e.SYN_REPORT, 0))


def make_profile(name, **actions):
    mapping = {}
    for button, action in actions.items():
        press_code, release_code = BUTTON_CODES[button]
        press, release = create_button_mapping(action)
        mapping[bytes([press_code])] = press
        mapping[bytes([release_code])] = release
    return Profile(
        name=name, app_id=name, mapping=mapping,
        capabilities=get_capabilities_from_mapping(mapping),
    )


class InputReuseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.factory = self.enter_mock_patch('tuxbox.device_base.UInput', side_effect=FakeUInput)
        self.device_config = self.enter_mock_patch('tuxbox.device_base.load_device_config', return_value={})
        self.load_profiles = self.enter_mock_patch('tuxbox.device_base.load_profiles')
        self.enter_mock_patch('tuxbox.device_base.GracefulKiller')
        self.driver = TuxBoxUSB()
        self.driver.send_haptic_config = AsyncMock()
        self.addCleanup(self.driver.cleanup)
        self.addCleanup(set_ctrl_key)

    def enter_mock_patch(self, target, **kwargs):
        patcher = patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def start(self, *profiles):
        self.driver.profiles = list(profiles)
        self.driver.initialize_profiles()
        return self.driver.controller

    def button(self, name, press=True):
        press_code, release_code = BUTTON_CODES[name]
        self.driver.process_button_code(bytearray([press_code if press else release_code]))

    async def test_focus_switch_releases_held_ctrl_and_reuses_both_devices(self):
        keyboard = make_profile('default', side='KEY_LEFTCTRL')
        scroll = make_profile('scroll', side='REL_WHEEL:1')
        old_device = self.start(keyboard, scroll)
        old_device.device.path = '/dev/input/event10'
        scroll_device = next(device for device in self.driver._input_devices.values() if device is not old_device)
        scroll_device.device.path = '/dev/input/event11'
        self.button('side')
        self.assertEqual(old_device.pressed, {e.KEY_LEFTCTRL})

        with self.assertLogs('tuxbox.device_base', level='INFO') as logs:
            await self.driver.on_window_change(WindowInfo(app_id='scroll'))

        self.assertIs(self.driver.controller, scroll_device)
        self.assertEqual(logs.output[:2], [
            "INFO:tuxbox.device_base:Virtual input device deactivated for profile 'default' (/dev/input/event10)",
            "INFO:tuxbox.device_base:Virtual input device activated for profile 'scroll' (/dev/input/event11)",
        ])
        self.assertEqual(old_device.events[-2:], [(e.EV_KEY, e.KEY_LEFTCTRL, 0), (e.EV_SYN, 0, 0)])
        self.button('side')
        self.button('side', press=False)
        self.assertEqual(scroll_device.events, [])
        self.button('side')
        self.assertEqual(scroll_device.events[0], (e.EV_REL, e.REL_WHEEL, 1))

        await self.driver.on_window_change(WindowInfo(app_id='other'))
        self.assertIs(self.driver.controller, old_device)
        self.assertEqual(self.factory.call_count, 2)
        self.driver.send_haptic_config.assert_awaited()
        old_device.close.assert_not_called()
        scroll_device.close.assert_not_called()

    def test_shared_device_releases_mouse_and_discards_deferred_action(self):
        default = make_profile('default', side='BTN_LEFT', top='KEY_A')
        default.on_release_controls.add('top')
        other = make_profile('other', side='BTN_LEFT', top='KEY_A')
        other.capabilities[e.EV_KEY].reverse()
        device = self.start(default, other)
        self.button('side')
        self.button('top')
        with self.assertLogs('tuxbox.device_base', level='INFO') as logs:
            self.driver.switch_profile(other)
        self.assertFalse(any('Virtual input device' in line for line in logs.output))
        self.assertIs(self.driver.controller, device)
        self.assertEqual(device.pressed, set())

        device.events.clear()
        self.button('side', press=False)
        self.button('top', press=False)
        self.assertEqual(device.events, [])
        self.factory.assert_called_once()
        device.close.assert_not_called()

    def test_reload_reuses_matching_devices_and_closes_removed_devices(self):
        default = make_profile('default', side='KEY_A')
        old_profile = make_profile('old', side='KEY_B')
        default_device = self.start(default, old_profile)
        self.driver.switch_profile(old_profile)
        old_device = self.driver.controller
        self.button('side')

        self.load_profiles.return_value = [default, make_profile('new', side='KEY_C')]
        self.driver.reload_config_mappings()

        self.assertIs(self.driver.controller, default_device)
        self.assertEqual(old_device.pressed, set())
        self.assertEqual(self.factory.call_count, 3)
        old_device.close.assert_called_once()
        default_device.close.assert_not_called()
        self.driver.cleanup()
        default_device.close.assert_called_once()

    def test_failed_reload_closes_staged_devices_and_keeps_active_profile(self):
        default = make_profile('default', side='KEY_LEFTCTRL')
        old_device = self.start(default)
        self.button('side')
        staged_device = FakeUInput({e.EV_KEY: [e.KEY_C]})
        self.factory.side_effect = [staged_device, OSError('uinput unavailable')]
        self.device_config.return_value = {'ctrl_key': 'right'}
        self.load_profiles.return_value = [
            default, make_profile('staged', side='KEY_C'), make_profile('fails', side='KEY_D'),
        ]

        with self.assertLogs('tuxbox.device_base', level='ERROR'):
            self.driver.reload_config_mappings()

        staged_device.close.assert_called_once()
        old_device.close.assert_not_called()
        self.assertIs(self.driver.controller, old_device)
        self.assertIs(self.driver.current_profile, default)
        self.assertEqual(self.driver.profiles, [default])
        self.assertEqual(old_device.pressed, {e.KEY_LEFTCTRL})
        self.assertEqual(parse_action('KEY_LEFTCTRL'), [(e.EV_KEY, e.KEY_LEFTCTRL, 1)])

    def test_disconnect_clears_suppressed_buttons_without_a_read_handle(self):
        default = make_profile('default', side='BTN_LEFT')
        other = make_profile('other', side='BTN_LEFT')
        device = self.start(default, other)
        device.device = None
        self.button('side')
        self.driver.switch_profile(other)
        self.assertEqual(device.pressed, set())

        self.driver.reset_connection_state()
        self.button('side')
        self.assertEqual(device.pressed, {e.BTN_LEFT})
