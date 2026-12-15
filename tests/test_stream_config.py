"""Regression tests for current and legacy camera YAML layouts."""
import unittest
from unittest.mock import Mock, patch

from camera.orbbec_camera import OrbbecCamera
from service.camera_service import camera_specs


class StreamConfigTests(unittest.TestCase):
    def setUp(self):
        self.camera = {"driver": "orbbec", "device_sn": "TEST"}
        self.color = {"width": 1280, "height": 720, "format": "MJPG", "fps": 30}
        self.depth = {"width": 1280, "height": 800, "format": "Y16", "fps": 30}

    def parse(self, streams, **settings):
        return camera_specs({"cameras": [{**self.camera, "streams": streams, **settings}]})[0]

    def test_stream_presence_and_default_alignment(self):
        for name, profile in (("color", self.color), ("depth", self.depth)):
            with self.subTest(name=name):
                spec = self.parse({name: profile})
                self.assertEqual(spec["streams"], [name])
                self.assertEqual(spec[name], profile)
                self.assertEqual(spec["align_mode"], "DISABLE")

    def test_nested_depth_mode_reaches_driver_with_both_profiles(self):
        for mode in ("SW_D2C", "HW_D2C", "DISABLE"):
            with self.subTest(mode=mode):
                depth = {**self.depth, "auto_exposure": True, "align_mode": mode}
                spec = self.parse({"depth": depth, "color": self.color})
                self.assertEqual(spec["streams"], ["depth", "color"])
                self.assertEqual(spec["color"], self.color)
                self.assertEqual(spec["depth"], depth)
                self.assertEqual(spec["align_mode"], mode)

    def test_legacy_layouts(self):
        settings = {"align_mode": "HW_D2C", "color": self.color, "depth": self.depth}
        multi = self.parse(["color", "depth"], **settings)
        single = camera_specs({"camera": {"device_sn": "TEST"},
                               "stream": {**settings, "type": "depth_and_color"}})[0]
        for spec in (multi, single):
            self.assertEqual(spec["streams"], ["color", "depth"])
            self.assertEqual(spec["align_mode"], "HW_D2C")
            self.assertEqual(spec["color"], self.color)
            self.assertEqual(spec["depth"], self.depth)

    def test_invalid_layouts_and_modes(self):
        dual = {"color": self.color, "depth": self.depth}
        cases = [
            ({}, {}),
            (dual, {"driver": ""}),
            (dual, {"driver": None}),
            ({"infrared": self.depth}, {}),
            ({"depth": None}, {}),
            ({"depth": {**self.depth, "align_mode": "SW_D2C"}}, {}),
            ({"color": {**self.color, "align_mode": "HW_D2C"}}, {}),
            ({**dual, "depth": {**self.depth, "align_mode": "SW_C2D"}}, {}),
            (dual, {"align_mode": "SW_D2C"}),
            (dual, {"color": self.color}),
            (["color", "color"], {"color": self.color}),
        ]
        for streams, extra in cases:
            with self.subTest(streams=streams, extra=extra), self.assertRaises(ValueError):
                self.parse(streams, **extra)

    def test_grouped_profiles_and_camera_controls(self):
        color = {
            "profile": {**self.color, "width": 1920, "height": 1080},
            "exposure": {"auto": False, "time_us": 10000, "gain": 3, "power_line_frequency": 50},
            "white_balance": {"auto": False, "temperature_k": 5000},
            "image": {"sharpness": 10, "saturation": 20, "contrast": 30},
        }
        depth = {"profile": self.depth, "align_mode": "SW_D2C", "auto_exposure": True}
        spec = self.parse({"color": color, "depth": depth})
        self.assertEqual(spec["color"], {"width": 1920, "height": 1080, "fps": 30, "format": "MJPG",
                                        "auto_exposure": False, "exposure_us": 10000, "gain": 3,
                                        "power_line_frequency": 50, "auto_white_balance": False,
                                        "white_balance": 5000, "sharpness": 10, "saturation": 20, "contrast": 30})
        self.assertEqual(spec["depth"], {**self.depth, "align_mode": "SW_D2C", "auto_exposure": True})
        self.assertEqual(spec["align_mode"], "SW_D2C")
        color["exposure"] = {"auto": True, "brightness": 16}
        self.assertEqual(self.parse({"color": color})["color"]["brightness"], 16)

    def test_grouped_profile_errors(self):
        for key in ("width", "height"):
            missing = {k: v for k, v in self.color.items() if k != key}
            with self.subTest(missing=key), self.assertRaisesRegex(ValueError, key):
                self.parse({"color": {"profile": missing}})
            for value in (0, -1, "720", True, None):
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, key):
                    self.parse({"color": {"profile": {**self.color, key: value}}})
        with self.assertRaisesRegex(ValueError, "resolution"):
            self.parse({"color": {"profile": {"resolution": "1280x720", "fps": 30, "format": "MJPG"}}})
        for invalid in ({"width": 1280}, {"exposure": 100}, {"gain": 1}, {"image": {"typo": 1}},
                        {"exposure": {"auto": True, "time_us": 10000}},
                        {"exposure": {"auto": False, "time_us": True}},
                        {"exposure": {"power_line_frequency": False}},
                        {"white_balance": {"temperature_k": 5000}}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.parse({"color": {"profile": self.color, **invalid}})

    def test_exposure_written_in_native_units(self):
        grouped = {"profile": self.color,
                   "exposure": {"auto": False, "time_us": 10000}}
        legacy = {**self.color, "auto_exposure": False, "exposure": 100}
        for pid, config, expected in ((0x0670, grouped, 10000), (0x0807, grouped, 100),
                                      (0x0670, legacy, 100), (0x0807, legacy, 100)):
            with self.subTest(pid=pid, config=config), patch.object(OrbbecCamera, "_init_camera"):
                spec = self.parse({"color": config})
                camera = OrbbecCamera("TEST", {**spec, "type": "color"})
                camera.device = Mock()
                camera.device.get_device_info.return_value.get_pid.return_value = pid
                with patch.object(camera, "_set_int_property") as write:
                    camera._configure_color()
                    write.assert_any_call("OB_PROP_COLOR_EXPOSURE_INT", expected)

    def test_unrepresentable_exposure_fails_before_writing(self):
        for pid, time_us in ((0x0807, 10001), (0xFFFF, 10000)):
            with self.subTest(pid=pid), patch.object(OrbbecCamera, "_init_camera"):
                spec = self.parse({"color": {"profile": self.color,
                                             "exposure": {"auto": False, "time_us": time_us}}})
                camera = OrbbecCamera("TEST", {**spec, "type": "color"})
                camera.device = Mock()
                camera.device.get_device_info.return_value.get_pid.return_value = pid
                with self.assertRaisesRegex(ValueError, "time_us"):
                    camera._configure_color()
                camera.device.set_bool_property.assert_not_called()
                camera.device.set_int_property.assert_not_called()


if __name__ == "__main__":
    unittest.main()
