import time

import httpx
import pytest

from backend.app.services.printer_providers.moonraker import MoonrakerPrinterClient


def _moonraker_status_with_cfs(active_filament="A"):
    return {
        "print_stats": {
            "state": "printing",
            "filename": "Cube_PLA_19m27s.gcode",
            "print_duration": 120.0,
        },
        "virtual_sdcard": {"progress": 0.25},
        "display_status": {"progress": 0.25},
        "extruder": {"temperature": 215.0, "target": 220.0},
        "heater_bed": {"temperature": 59.0, "target": 60.0},
        "box": {
            "filament": 1,
            "state": "connect",
            "auto_refill": 1,
            "enable": 1,
            "same_material": [
                ["101001", "00A2989", ["T1A"], "PLA"],
                ["001001", "0fff014", ["T1B"], "PLA"],
                ["001001", "0ffffff", ["T1C"], "PLA"],
                ["001001", "09ea7ae", ["T1D"], "PLA"],
            ],
            "T1": {
                "state": "connect",
                "filament": active_filament,
                "temperature": "25",
                "dry_and_humidity": "48",
                "version": "1.4.2",
                "sn": "10000949645L325LWVB",
                "mode": "2",
                "remain_len": ["41", "100", "100", "100"],
                "color_value": ["00A2989", "0fff014", "0ffffff", "09ea7ae"],
                "material_type": ["101001", "001001", "001001", "001001"],
                "vender": [
                    "7C2250276A210100100A29890165000001000000",
                    "unknown",
                    "unknown",
                    "unknown",
                ],
                "change_color_num": ["0", -1, -1, -1],
            },
            "T2": {"state": "None"},
            "T3": {"state": "None"},
            "T4": {"state": "None"},
        },
        "filament_rack": {
            "remain_material_color": "0ffffff",
            "remain_material_type": "001001",
            "remain_material_velocity": 575.0,
        },
        "filament_switch_sensor filament_sensor": {"filament_detected": True},
    }


def _moonraker_status_with_snapmaker_u1():
    return {
        "print_stats": {
            "state": "printing",
            "filename": "U1_four_nozzle_test.gcode",
            "print_duration": 300.0,
            "estimated_time": 900.0,
            "info": {"current_layer": 8, "total_layer": 25},
        },
        "virtual_sdcard": {"progress": 0.2656660911143578, "file_position": 30003, "file_size": 112935},
        "display_status": {"progress": 0.41},
        "heater_bed": {"temperature": 60.0, "target": 65.0},
        "toolhead": {"extruder": "extruder2"},
        "temperature_sensor cavity": {"temperature": 34.5},
        "extruder": {"temperature": 205.0, "target": 210.0, "nozzle_diameter": 0.4},
        "extruder1": {"temperature": 35.0, "target": 0.0, "nozzle_diameter": 0.4},
        "extruder2": {"temperature": 215.0, "target": 220.0, "nozzle_diameter": 0.6},
        "extruder3": {"temperature": 31.0, "target": 0.0, "nozzle_diameter": 0.8},
        "filament_feed left": {
            "extruder1": {
                "module_exist": True,
                "filament_detected": True,
                "channel_state": "preload_finish",
                "channel_error": "ok",
            },
            "extruder0": {
                "module_exist": True,
                "filament_detected": True,
                "channel_state": "preload_finish",
                "channel_error": "ok",
                "filament_info": {
                    "MAIN_TYPE": "PLA",
                    "SUB_TYPE": "Matte",
                    "VENDOR": "Snapmaker",
                    "RGB_1": 0x3366CC,
                    "WEIGHT": 1000,
                    "remaining_weight": 640,
                    "CARD_UID": "ABC123",
                },
            },
        },
        "filament_feed right": {
            "extruder2": {
                "module_exist": True,
                "filament_detected": True,
                "channel_state": "load_finish",
                "channel_action_state": "load_finish",
                "channel_error": "ok",
                "tray_type": "PETG",
                "tray_color": "#ff8800",
                "remain": 42,
            },
            "extruder3": {
                "module_exist": True,
                "filament_detected": False,
                "channel_state": "wait_insert",
                "channel_error": "ok",
            },
        },
        "print_task_config": {
            "filament_vendor": ["Snapmaker", "Snapmaker", "Polymaker", "NONE"],
            "filament_type": ["PLA", "PLA", "PLA", "NONE"],
            "filament_sub_type": ["SnapSpeed", "SnapSpeed", "PolyLite", "NONE"],
            "filament_color_rgba": ["E72F1DFF", "080A0DFF", "1E88E5FF", "FFFFFFFF"],
            "filament_official": [True, True, False, False],
            "filament_sku": [900002, 900001, 0, 0],
            "filament_edit": [False, False, True, True],
            "filament_exist": [True, True, True, False],
        },
    }


def test_moonraker_normalizes_creality_k2_cfs_box_to_ams_shape(monkeypatch):
    client = MoonrakerPrinterClient("http://k2-plus.local:7125", printer_model="Creality K2 Plus")
    status = _moonraker_status_with_cfs("A")
    base_status = {
        key: status[key] for key in ("print_stats", "virtual_sdcard", "display_status", "extruder", "heater_bed")
    }
    cfs_status = {key: status[key] for key in ("box", "filament_rack", "filament_switch_sensor filament_sensor")}
    monkeypatch.setattr(client, "_query_objects", lambda object_names: base_status)
    monkeypatch.setattr(client, "_query_cfs_status", lambda *args, **kwargs: cfs_status)
    monkeypatch.setattr(client, "_query_fan_status", lambda *args, **kwargs: {})

    assert client.request_status_update() is True

    assert client.state.state == "RUNNING"
    assert client.state.progress == 25.0
    assert client.state.raw_data["box"]["state"] == "connect"
    assert client.state.raw_data["filament_rack"]["remain_material_type"] == "001001"
    assert client.state.raw_data["cfs"]["active_slots"] == ["T1A"]
    assert client.state.tray_now == 0
    assert client.state.raw_data["cfs"]["filament_detected"] is True

    ams = client.state.raw_data["ams"]
    assert len(ams) == 1
    assert ams[0]["id"] == 0
    assert ams[0]["humidity"] == 48
    assert ams[0]["temp"] == 25
    assert ams[0]["name"] == "CFS T1"
    assert ams[0]["tray"] == [
        {
            "id": 0,
            "slot": "T1A",
            "tray_type": "PLA",
            "material_code": "101001",
            "tray_color": "#0A2989",
            "remain": 41,
            "active": True,
            "state": 11,
            "tray_uuid": "T1A",
            "tag_uid": "",
            "vendor": "7C2250276A210100100A29890165000001000000",
        },
        {
            "id": 1,
            "slot": "T1B",
            "tray_type": "PLA",
            "material_code": "001001",
            "tray_color": "#fff014",
            "remain": 100,
            "active": False,
            "state": 11,
            "tray_uuid": "T1B",
            "tag_uid": "",
            "vendor": "unknown",
        },
        {
            "id": 2,
            "slot": "T1C",
            "tray_type": "PLA",
            "material_code": "001001",
            "tray_color": "#ffffff",
            "remain": 100,
            "active": False,
            "state": 11,
            "tray_uuid": "T1C",
            "tag_uid": "",
            "vendor": "unknown",
        },
        {
            "id": 3,
            "slot": "T1D",
            "tray_type": "PLA",
            "material_code": "001001",
            "tray_color": "#9ea7ae",
            "remain": 100,
            "active": False,
            "state": 11,
            "tray_uuid": "T1D",
            "tag_uid": "",
            "vendor": "unknown",
        },
    ]


def test_moonraker_keeps_cfs_trays_when_active_filament_is_none(monkeypatch):
    client = MoonrakerPrinterClient("http://k2-plus.local:7125", printer_model="Creality K2 Plus")
    status = _moonraker_status_with_cfs("None")
    base_status = {
        key: status[key] for key in ("print_stats", "virtual_sdcard", "display_status", "extruder", "heater_bed")
    }
    cfs_status = {key: status[key] for key in ("box", "filament_rack", "filament_switch_sensor filament_sensor")}
    monkeypatch.setattr(client, "_query_objects", lambda object_names: base_status)
    monkeypatch.setattr(client, "_query_cfs_status", lambda *args, **kwargs: cfs_status)
    monkeypatch.setattr(client, "_query_fan_status", lambda *args, **kwargs: {})

    assert client.request_status_update() is True

    assert client.state.raw_data["cfs"]["active_slots"] == []
    assert client.state.tray_now == 255
    trays = client.state.raw_data["ams"][0]["tray"]
    assert [tray["slot"] for tray in trays] == ["T1A", "T1B", "T1C", "T1D"]
    assert all(tray["active"] is False for tray in trays)
    assert all(tray["state"] == 11 for tray in trays)


def test_moonraker_normalizes_snapmaker_u1_nozzles_chamber_and_feed_slots(monkeypatch):
    client = MoonrakerPrinterClient("http://snapmaker-u1.local:7125", printer_model="Snapmaker U1")
    status = _moonraker_status_with_snapmaker_u1()
    base_status = {
        key: status[key] for key in ("print_stats", "virtual_sdcard", "display_status", "heater_bed", "toolhead")
    }
    u1_status = {
        key: value
        for key, value in status.items()
        if key
        in {
            "temperature_sensor cavity",
            "extruder",
            "extruder1",
            "extruder2",
            "extruder3",
            "filament_feed left",
            "filament_feed right",
            "print_task_config",
        }
    }
    monkeypatch.setattr(client, "_query_objects", lambda object_names: base_status)
    monkeypatch.setattr(client, "_query_cfs_status", lambda *args, **kwargs: {})
    monkeypatch.setattr(client, "_query_snapmaker_u1_status", lambda *args, **kwargs: u1_status)
    monkeypatch.setattr(client, "_query_fan_status", lambda *args, **kwargs: {})

    assert client.request_status_update() is True

    assert client.state.state == "RUNNING"
    assert client.state.progress == 41.0
    assert client.state.remaining_time == 10
    assert client.state.layer_num == 8
    assert client.state.total_layers == 25
    assert client.state.active_extruder == 2
    assert client.state.temperatures["chamber"] == 34.5
    assert client.state.temperatures["nozzle"] == 205.0
    assert client.state.temperatures["nozzle_3"] == 215.0
    assert [nozzle.nozzle_diameter for nozzle in client.state.nozzles] == ["0.4", "0.4", "0.6", "0.8"]

    ams = client.state.raw_data["ams"]
    snapmaker = client.state.raw_data["snapmaker_u1"]
    assert ams[0]["name"] == "Snapmaker U1 Feeders"
    assert ams[0]["module_type"] == "snapmaker_u1"
    assert [tray["slot"] for tray in ams[0]["tray"]] == ["U1-E0", "U1-E1", "U1-E2", "U1-E3"]
    assert ams[0]["tray"][0]["tray_type"] == "PLA"
    assert ams[0]["tray"][0]["tray_sub_brands"] == "SnapSpeed"
    assert ams[0]["tray"][0]["tray_color"] == "#E72F1D"
    assert ams[0]["tray"][0]["remain"] == 64
    assert ams[0]["tray"][0]["remaining_weight"] == 640
    assert ams[0]["tray"][0]["filament_source"] == "rfid"
    assert ams[0]["tray"][2]["tray_type"] == "PLA"
    assert ams[0]["tray"][2]["tray_sub_brands"] == "PolyLite"
    assert ams[0]["tray"][2]["tray_color"] == "#1E88E5"
    assert ams[0]["tray"][2]["filament_source"] == "manual"
    assert ams[0]["tray"][2]["loaded_to_extruder"] is True
    assert ams[0]["tray"][2]["active"] is True
    assert ams[0]["tray"][3]["state"] == 9
    assert ams[0]["tray"][3]["tray_color"] is None
    assert snapmaker["loaded_to_extruder_slots"] == ["U1-E2"]
    assert snapmaker["loaded_to_feeder_slots"] == ["U1-E0", "U1-E1", "U1-E2"]


def test_moonraker_snapmaker_u1_clears_active_extruder_when_toolhead_reports_none(monkeypatch):
    client = MoonrakerPrinterClient("http://snapmaker-u1.local:7125", printer_model="Snapmaker U1")
    status = _moonraker_status_with_snapmaker_u1()
    status["toolhead"] = {"extruder": ""}
    base_status = {
        key: status[key] for key in ("print_stats", "virtual_sdcard", "display_status", "extruder", "heater_bed")
    }
    u1_status = {
        key: value
        for key, value in status.items()
        if key not in {"print_stats", "virtual_sdcard", "display_status", "extruder", "heater_bed"}
    }
    monkeypatch.setattr(client, "_query_objects", lambda object_names: base_status)
    monkeypatch.setattr(client, "_query_cfs_status", lambda *args, **kwargs: {})
    monkeypatch.setattr(client, "_query_fan_status", lambda *args, **kwargs: {})
    monkeypatch.setattr(client, "_query_snapmaker_u1_status", lambda *args, **kwargs: u1_status)

    assert client.request_status_update() is True

    assert client.state.active_extruder == -1
    assert client.state.tray_now == 255
    trays = client.state.raw_data["ams"][0]["tray"]
    assert [tray["slot"] for tray in trays if tray.get("active")] == []
    assert client.state.raw_data["snapmaker_u1"]["active_extruder"] is None


def test_moonraker_controls_snapmaker_u1_cavity_fan(monkeypatch):
    client = MoonrakerPrinterClient("http://snapmaker-u1.local:7125", printer_model="Snapmaker U1")
    sent: list[str] = []
    monkeypatch.setattr(client, "_available_objects", lambda: ["fan", "fan_generic cavity_fan"])
    monkeypatch.setattr(client, "send_gcode", lambda script: sent.append(script) or True)

    assert client.set_fan_speed("chamber", 50) is True
    assert sent == ["SET_FAN_SPEED FAN=cavity_fan SPEED=0.50"]


def test_moonraker_controls_part_cooling_fan_with_m106(monkeypatch):
    client = MoonrakerPrinterClient("http://moonraker.local:7125", printer_model="Generic Klipper Printer")
    sent: list[str] = []
    monkeypatch.setattr(client, "_available_objects", lambda: ["fan"])
    monkeypatch.setattr(client, "send_gcode", lambda script: sent.append(script) or True)

    assert client.set_fan_speed("part", 50) is True
    assert sent == ["M106 S128"]


@pytest.mark.parametrize(
    ("objects", "expected"),
    [
        # Light objects reported by real K2 OpenHost, K1, SV08 and Zero configs.
        (["output_pin LED", "output_pin axis_twist_compensation", "fan"], "output_pin LED"),
        (
            ["led chamber_led", "led nozzle_light", "neopixel bed_lights", "output_pin chamber_heater"],
            "led chamber_led",
        ),
        (["neopixel my_ebb_leds", "output_pin chamber_led"], "output_pin chamber_led"),
        (["led main_led", "output_pin nozzle_led", "neopixel chamber_led"], "led main_led"),
        (["output_pin beeper", "fan"], None),
    ],
)
def test_moonraker_picks_main_light(objects, expected):
    from backend.app.services.printer_providers.moonraker import _moonraker_light_object

    assert _moonraker_light_object(objects) == expected


@pytest.mark.parametrize(
    ("objects", "on", "script"),
    [
        (["output_pin LED"], True, "SET_PIN PIN=LED VALUE=1"),
        (["led chamber_led"], False, "SET_LED LED=chamber_led RED=0 GREEN=0 BLUE=0 WHITE=0"),
    ],
)
def test_moonraker_controls_chamber_light(monkeypatch, objects, on, script):
    client = MoonrakerPrinterClient("http://moonraker.local:7125", printer_model="Generic Klipper Printer")
    sent: list[str] = []
    monkeypatch.setattr(client, "_available_objects", lambda: objects)
    monkeypatch.setattr(client, "send_gcode", lambda s: sent.append(s) or True)

    assert client.set_chamber_light(on) is True
    assert sent == [script]
    assert client.state.chamber_light is on


def test_moonraker_chamber_light_without_light_object_fails(monkeypatch):
    client = MoonrakerPrinterClient("http://moonraker.local:7125", printer_model="Generic Klipper Printer")
    monkeypatch.setattr(client, "_available_objects", lambda: ["fan"])
    monkeypatch.setattr(client, "send_gcode", lambda s: pytest.fail(f"unexpected gcode {s}"))

    assert client.set_chamber_light(True) is False


def test_moonraker_sets_print_speed_with_m220(monkeypatch):
    client = MoonrakerPrinterClient("http://moonraker.local:7125", printer_model="Generic Klipper Printer")
    sent: list[str] = []
    monkeypatch.setattr(client, "send_gcode", lambda s: sent.append(s) or True)

    assert client.set_print_speed(3) is True
    assert client.set_print_speed(9) is False
    assert sent == ["M220 S124"]
    assert client.state.speed_level == 3


def test_moonraker_status_poll_reads_light_and_speed(monkeypatch):
    client = MoonrakerPrinterClient("http://moonraker.local:7125", printer_model="Generic Klipper Printer")
    base_status = {
        "print_stats": {"state": "printing", "filename": "part.gcode"},
        "virtual_sdcard": {"progress": 0.5},
        "gcode_move": {"speed_factor": 1.66},
    }
    light_status = {"led chamber_led": {"color_data": [[0.0, 0.0, 0.0, 0.25]]}}
    monkeypatch.setattr(
        client,
        "_query_objects",
        lambda names: light_status if names == ["led chamber_led"] else dict(base_status),
    )
    monkeypatch.setattr(client, "_available_objects", lambda: ["led chamber_led", "led nozzle_light"])
    monkeypatch.setattr(client, "_query_fan_status", lambda *args, **kwargs: {})
    monkeypatch.setattr(client, "_query_cfs_status", lambda *args, **kwargs: {})
    monkeypatch.setattr(client, "_query_snapmaker_u1_status", lambda *args, **kwargs: {})

    assert client.request_status_update() is True
    assert client.state.chamber_light is True
    assert client.state.speed_level == 4

    light_status["led chamber_led"] = {"color_data": [[0.0, 0.0, 0.0, 0.0]]}
    client.request_status_update()
    assert client.state.chamber_light is False


def test_moonraker_status_poll_reads_and_skips_excluded_objects(monkeypatch):
    client = MoonrakerPrinterClient("http://moonraker.local:7125", printer_model="Generic Klipper Printer")
    # Shape of a real Klipper `exclude_object` reply (names anonymised).
    exclude_status = {
        "exclude_object": {
            "objects": [
                {"name": "PART_ID_0_COPY_0", "center": [100.0, 50.0], "polygon": [[90.0, 40.0], [110.0, 60.0]]},
                {"name": "PART_ID_1_COPY_0", "center": [100.0, 150.0], "polygon": [[90.0, 140.0], [110.0, 160.0]]},
                {"name": "PART_ID_2_COPY_0"},
            ],
            "excluded_objects": ["PART_ID_1_COPY_0"],
            "current_object": "PART_ID_0_COPY_0",
        }
    }
    monkeypatch.setattr(
        client,
        "_query_objects",
        lambda names: exclude_status if names == ["exclude_object"] else {"print_stats": {"state": "printing"}},
    )
    monkeypatch.setattr(client, "_available_objects", lambda: ["exclude_object"])
    monkeypatch.setattr(client, "_query_fan_status", lambda *args, **kwargs: {})
    monkeypatch.setattr(client, "_query_cfs_status", lambda *args, **kwargs: {})
    monkeypatch.setattr(client, "_query_snapmaker_u1_status", lambda *args, **kwargs: {})
    sent: list[str] = []
    monkeypatch.setattr(client, "send_gcode", lambda s: sent.append(s) or True)

    assert client.request_status_update() is True
    assert client.state.printable_objects == {
        0: {"name": "PART_ID_0_COPY_0", "x": 100.0, "y": 50.0},
        1: {"name": "PART_ID_1_COPY_0", "x": 100.0, "y": 150.0},
        2: {"name": "PART_ID_2_COPY_0", "x": None, "y": None},
    }
    assert client.state.skipped_objects == [1]
    assert client.state.printable_objects_bbox_all == [90.0, 40.0, 110.0, 160.0]

    assert client.skip_objects([0, 2]) is True
    assert sent == ["EXCLUDE_OBJECT NAME=PART_ID_0_COPY_0\nEXCLUDE_OBJECT NAME=PART_ID_2_COPY_0"]
    assert client.state.skipped_objects == [1, 0, 2]
    assert client.skip_objects([7]) is False

    # A new print without labelled objects clears the list.
    exclude_status["exclude_object"] = {"objects": [], "excluded_objects": []}
    client.request_status_update()
    assert (client.state.printable_objects, client.state.skipped_objects) == ({}, [])


def test_moonraker_complete_state_clamps_progress_and_remaining_time(monkeypatch):
    client = MoonrakerPrinterClient("http://k2-plus.local:7125", printer_model="Creality K2 Plus")
    status = _moonraker_status_with_cfs("None")
    status["print_stats"] = {
        "state": "complete",
        "filename": "short-test.gcode",
        "print_duration": 90.0,
        "total_duration": 95.0,
    }
    # K2 firmware can leave display/virtual_sdcard progress behind on very short
    # jobs after print_stats has already moved to complete. Terminal states must
    # win over stale fractional progress so the dashboard and archive lifecycle
    # don't keep showing an in-progress ETA.
    status["virtual_sdcard"] = {"progress": 0.18, "file_position": 1234}
    status["display_status"] = {"progress": 0.18}
    base_status = {
        key: status[key] for key in ("print_stats", "virtual_sdcard", "display_status", "extruder", "heater_bed")
    }
    cfs_status = {key: status[key] for key in ("box", "filament_rack", "filament_switch_sensor filament_sensor")}
    monkeypatch.setattr(client, "_query_objects", lambda object_names: base_status)
    monkeypatch.setattr(client, "_query_cfs_status", lambda *args, **kwargs: cfs_status)
    monkeypatch.setattr(client, "_query_fan_status", lambda *args, **kwargs: {})

    assert client.request_status_update() is True

    assert client.state.state == "FINISH"
    assert client.state.progress == 100.0
    assert client.state.remaining_time == 0


def test_moonraker_uses_file_position_progress_when_fractional_progress_is_stale(monkeypatch):
    client = MoonrakerPrinterClient("http://k2-plus.local:7125", printer_model="Creality K2 Plus")
    status = _moonraker_status_with_cfs("A")
    status["print_stats"] = {
        "state": "printing",
        "filename": "tiny-cube.gcode",
        "print_duration": 30.0,
        "estimated_time": 90.0,
    }
    status["virtual_sdcard"] = {"progress": 0.21, "file_position": 6000, "file_size": 10000}
    status["display_status"] = {"progress": 0.21}
    base_status = {
        key: status[key] for key in ("print_stats", "virtual_sdcard", "display_status", "extruder", "heater_bed")
    }
    cfs_status = {key: status[key] for key in ("box", "filament_rack", "filament_switch_sensor filament_sensor")}
    monkeypatch.setattr(client, "_query_objects", lambda object_names: base_status)
    monkeypatch.setattr(client, "_query_cfs_status", lambda *args, **kwargs: cfs_status)
    monkeypatch.setattr(client, "_query_fan_status", lambda *args, **kwargs: {})

    assert client.request_status_update() is True

    assert client.state.state == "RUNNING"
    assert client.state.progress == 60.0
    assert client.state.remaining_time == 1


def test_moonraker_send_gcode_treats_verified_read_timeout_as_accepted(monkeypatch):
    client = MoonrakerPrinterClient("http://k2-plus.local:7125", printer_model="Creality K2 Plus")
    refreshed = False

    def timeout_post(path, data):
        raise __import__("httpx").ReadTimeout("timed out")

    def refresh_status():
        nonlocal refreshed
        refreshed = True
        client.state.connected = True
        return True

    monkeypatch.setattr(client, "_post", timeout_post)
    monkeypatch.setattr(client, "request_status_update", refresh_status)

    assert client.send_gcode("G28") is True
    assert refreshed is True


def test_moonraker_discovers_and_normalizes_webcams(monkeypatch):
    client = MoonrakerPrinterClient("http://k2-plus.local:7125", printer_model="Creality K2 Plus")
    client.state.connected = True  # skip live connect() in discover_webcams
    monkeypatch.setattr(
        client,
        "_get",
        lambda path: {
            "webcams": [
                {
                    "name": "Nozzle Cam",
                    "stream_url": "/webcam/?action=stream",
                    "snapshot_url": "http://camera.local/snapshot.jpg",
                }
            ]
        },
    )

    assert client.discover_webcams() == [
        {
            "name": "Nozzle Cam",
            # Relative webcam paths resolve to the UI host (port 80), not Moonraker :7125
            "stream_url": "http://k2-plus.local/webcam/?action=stream",
            "snapshot_url": "http://camera.local/snapshot.jpg",
            "camera_type": "mjpeg",
            "enabled": True,
            "raw": {
                "name": "Nozzle Cam",
                "stream_url": "/webcam/?action=stream",
                "snapshot_url": "http://camera.local/snapshot.jpg",
            },
        }
    ]


def test_moonraker_webcam_discovery_returns_empty_for_k2_without_moonraker_webcams(monkeypatch):
    client = MoonrakerPrinterClient("http://k2-plus.local:7125", printer_model="Creality K2 Plus")
    client.state.connected = True
    monkeypatch.setattr(client, "_get", lambda path: {"webcams": []})

    assert client.discover_webcams() == []


def test_moonraker_relative_webcam_url_uses_ui_port_not_api_port():
    from backend.app.services.printer_providers.moonraker import _absolute_moonraker_camera_url

    assert (
        _absolute_moonraker_camera_url(
            "http://10.0.0.126:7125",
            "/webcam/?action=stream",
        )
        == "http://10.0.0.126/webcam/?action=stream"
    )
    assert (
        _absolute_moonraker_camera_url(
            "http://10.0.0.126",
            "/webcam/?action=stream",
        )
        == "http://10.0.0.126/webcam/?action=stream"
    )


def test_moonraker_cfs_load_uses_verified_m8200_slot_select(monkeypatch):
    client = MoonrakerPrinterClient("http://k2-plus.local:7125", printer_model="Creality K2 Plus")
    sent: list[str] = []

    monkeypatch.setattr(client, "send_gcode", lambda script: sent.append(script) or True)

    assert client.ams_load_filament(2) is True

    assert sent == ["M8200 P\nM8200 L I=2\nM8200 O"]


def test_moonraker_cfs_unload_uses_verified_m8200_sequence(monkeypatch):
    client = MoonrakerPrinterClient("http://k2-plus.local:7125", printer_model="Creality K2 Plus")
    sent: list[str] = []

    monkeypatch.setattr(client, "send_gcode", lambda script: sent.append(script) or True)

    assert client.ams_unload_filament(1) is True

    assert sent == ["M8200 P\nM8200 C\nM8200 R\nM8200 O"]


def test_moonraker_cfs_load_rejects_invalid_slot():
    client = MoonrakerPrinterClient("http://k2-plus.local:7125", printer_model="Creality K2 Plus")

    assert client.ams_load_filament(16) is False


def test_moonraker_start_print_selects_mapped_cfs_slot_before_print(monkeypatch):
    client = MoonrakerPrinterClient("http://k2-plus.local:7125", printer_model="Creality K2 Plus")
    client.state.raw_data["cfs"] = {"type": "creality_cfs"}
    client.state.raw_data["ams"] = [{"id": 0, "module_type": "cfs", "tray": []}]
    client.state.tray_now = 0
    sent: list[str] = []
    posts: list[tuple[str, dict]] = []

    def send_gcode(script: str) -> bool:
        sent.append(script)
        if "M8200 L I=1" in script:
            client.state.tray_now = 1
        elif "M8200 R" in script:
            client.state.tray_now = 255
        return True

    monkeypatch.setattr(client, "send_gcode", send_gcode)
    monkeypatch.setattr(client, "request_status_update", lambda: True)
    monkeypatch.setattr(client, "_post", lambda path, payload: posts.append((path, payload)) or {})

    assert client.start_print("models/cube.gcode", ams_mapping=[1]) is True

    assert sent == [
        "M8200 P\nM8200 C\nM8200 R\nM8200 O",
        "M8200 P\nM8200 L I=1\nM8200 O",
    ]
    assert posts == [("printer/print/start", {"filename": "models/cube.gcode"})]


def test_moonraker_start_print_does_not_reload_already_selected_cfs_slot(monkeypatch):
    client = MoonrakerPrinterClient("http://k2-plus.local:7125", printer_model="Creality K2 Plus")
    client.state.raw_data["cfs"] = {"type": "creality_cfs"}
    client.state.raw_data["ams"] = [{"id": 0, "module_type": "cfs", "tray": []}]
    client.state.tray_now = 2
    sent: list[str] = []
    posts: list[tuple[str, dict]] = []

    monkeypatch.setattr(client, "send_gcode", lambda script: sent.append(script) or True)
    monkeypatch.setattr(client, "request_status_update", lambda: True)
    monkeypatch.setattr(client, "_post", lambda path, payload: posts.append((path, payload)) or {})

    assert client.start_print("models/cube.gcode", ams_mapping=[2]) is True

    assert sent == []
    assert posts == [("printer/print/start", {"filename": "models/cube.gcode"})]


def test_moonraker_start_print_aborts_when_cfs_slot_selection_cannot_be_verified(monkeypatch):
    client = MoonrakerPrinterClient("http://k2-plus.local:7125", printer_model="Creality K2 Plus")
    client.state.raw_data["cfs"] = {"type": "creality_cfs"}
    client.state.raw_data["ams"] = [{"id": 0, "module_type": "cfs", "tray": []}]
    client.state.tray_now = 0
    sent: list[str] = []
    posts: list[tuple[str, dict]] = []

    monkeypatch.setattr(client, "send_gcode", lambda script: sent.append(script) or True)
    monkeypatch.setattr(client, "request_status_update", lambda: True)
    monkeypatch.setattr(client, "_post", lambda path, payload: posts.append((path, payload)) or {})

    assert client.start_print("models/cube.gcode", ams_mapping=[1]) is False

    assert sent == [
        "M8200 P\nM8200 C\nM8200 R\nM8200 O",
        "M8200 P\nM8200 L I=1\nM8200 O",
    ]
    assert posts == []


def test_moonraker_cfs_refresh_is_disabled_after_k2_firmware_crash_report(monkeypatch):
    client = MoonrakerPrinterClient("http://k2-plus.local:7125", printer_model="Creality K2 Plus")
    sent: list[str] = []
    monkeypatch.setattr(client, "_get", lambda path: {"objects": ["box", "gcode_macro BOX_INFO_REFRESH"]})
    monkeypatch.setattr(client, "send_gcode", lambda script: sent.append(script) or True)

    assert client.ams_refresh_tray(0, 1) == (False, "CFS RFID refresh is disabled for Creality K2 printers")
    assert sent == []


def test_moonraker_list_files_accepts_storage_keyword_and_uses_it(monkeypatch):
    client = MoonrakerPrinterClient("http://k2-plus.local:7125", printer_model="Creality K2 Plus")
    requested: list[str] = []

    def fake_get(path):
        requested.append(path)
        return {"result": [{"path": "cube.gcode", "size": 42, "modified": 1700000000}]}

    monkeypatch.setattr(client, "_get", fake_get)

    files = client.list_files("/", storage="gcodes")

    assert requested == ["server/files/list?root=gcodes"]
    assert files[0]["name"] == "cube.gcode"


def test_moonraker_list_files_tries_common_k2_roots_when_default_root_is_empty(monkeypatch):
    client = MoonrakerPrinterClient("http://k2-plus.local:7125", printer_model="Creality K2 Plus")
    requested: list[str] = []

    def fake_get(path):
        requested.append(path)
        if path == "server/files/list?root=gcodes":
            return {"result": []}
        if path == "server/files/list?root=local":
            return {"result": [{"path": "benchy.gcode", "size": 100}]}
        return {"result": []}

    monkeypatch.setattr(client, "_get", fake_get)

    files = client.list_files("/")

    assert requested[:2] == ["server/files/list?root=gcodes", "server/files/list?root=local"]
    assert files[0]["name"] == "benchy.gcode"


def test_moonraker_list_files_returns_empty_when_valid_root_is_empty_and_fallback_roots_fail(monkeypatch):
    client = MoonrakerPrinterClient("http://k2-plus.local:7125", printer_model="Creality K2 Plus")

    def fake_get(path):
        if path == "server/files/list?root=gcodes":
            return {"result": []}
        raise RuntimeError("root not found")

    monkeypatch.setattr(client, "_get", fake_get)

    assert client.list_files("/") == []


def test_moonraker_list_files_filters_flat_root_listing_to_requested_folder(monkeypatch):
    client = MoonrakerPrinterClient("http://k2-plus.local:7125", printer_model="Creality K2 Plus")

    def fake_get(path):
        assert path == "server/files/list?root=gcodes&path=cache"
        return {
            "result": [
                {"path": "cube.gcode", "size": 42},
                {"path": "cache/cached-cube.gcode", "size": 100},
                {"path": "cache/nested/hidden.gcode", "size": 200},
                {"path": "models/model.gcode", "size": 300},
            ]
        }

    monkeypatch.setattr(client, "_get", fake_get)

    files = client.list_files("/cache", storage="gcodes")

    assert [file["name"] for file in files] == ["cached-cube.gcode", "nested"]
    assert [file["type"] for file in files] == ["file", "directory"]
    assert [file["path"] for file in files] == ["/cache/cached-cube.gcode", "/cache/nested"]


@pytest.mark.parametrize(
    ("method_name", "expected_path"),
    [
        ("pause_print", "printer/print/pause"),
        ("resume_print", "printer/print/resume"),
    ],
)
def test_moonraker_print_control_commands_use_the_expected_endpoint(monkeypatch, method_name, expected_path):
    client = MoonrakerPrinterClient("http://klipper.local:7125")
    calls = []

    def fake_post(path, payload):
        calls.append((path, payload))
        return {"result": "ok"}

    monkeypatch.setattr(client, "_post", fake_post)

    assert getattr(client, method_name)() is True
    assert calls == [(expected_path, {})]


@pytest.mark.parametrize("method_name", ["pause_print", "resume_print"])
def test_moonraker_print_control_commands_preserve_transport_errors(monkeypatch, method_name):
    client = MoonrakerPrinterClient("http://klipper.local:7125")

    def failing_post(path, payload):
        raise RuntimeError("Moonraker rejected command")

    monkeypatch.setattr(client, "_post", failing_post)

    with pytest.raises(RuntimeError, match="Moonraker rejected command"):
        getattr(client, method_name)()


def _k2_openhost_slot(index, **values):
    slot = {
        "index": index,
        "present": False,
        "loaded": False,
        "material": "",
        "color": "",
        "brand": "",
        "name": "",
        "source": "manual",
        "rfid_code": "",
        "rfid_active": False,
        "rfid_percent": None,
        "humidity_pct": 30,
        "external": False,
    }
    slot.update(values)
    return slot


def _k2_openhost_cfs_status():
    """Anonymized K2 OpenHost (Kalico) `box` + `box_cfs_runtime` payload."""
    return {
        "box": {
            "api_version": 1,
            "state": "PRINT",
            "temp_c": 27,
            "humidity_pct": 30,
            "loaded_slot": 1,
            "print_info": {
                "filename": "part.gcode",
                "tools": [{"tool": 0, "color": "#F75403", "material": "PETG", "name": "Generic PETG"}],
            },
            "print_mapping": {"filename": "part.gcode", "map": {"0": 1}, "active_tool": 0, "active_slot": 1},
            "filament_detected": True,
            # Creality-compat keys OpenHost also exposes; they must not trigger the T1..T4 parser.
            "filament": 1,
            "same_material": [],
            "slots": [
                _k2_openhost_slot(0),
                _k2_openhost_slot(
                    1,
                    present=True,
                    loaded=True,
                    material="PETG",
                    color="#F75403",
                    brand="Acme",
                    name="Acme PETG HF",
                    source="rfid",
                    rfid_active=True,
                    rfid_percent=40.2,
                ),
                _k2_openhost_slot(
                    2, present=True, material="PLA", color="#B1BEC6", brand="Acme", name="Acme PLA", rfid_percent=50.0
                ),
                _k2_openhost_slot(3),
                _k2_openhost_slot(4, present=True, external=True, humidity_pct=None),
            ],
            "boxes": [
                {"address": 1, "online": True, "temp_c": 27, "humidity_pct": 30, "slots": [0, 1, 2, 3]},
            ],
        },
        "box_cfs_runtime": {"k2oh": True, "firmware_family": "k2oh", "supported": True},
    }


def test_moonraker_maps_k2_openhost_cfs_slots_to_ams_shape():
    client = MoonrakerPrinterClient("http://k2.local:7125", printer_model="K2")

    client._apply_creality_cfs_box(_k2_openhost_cfs_status())

    ams = client.state.raw_data["ams"]
    assert [(unit["id"], unit["name"], unit["humidity"], unit["temp"]) for unit in ams] == [(0, "CFS T1", 30, 27)]
    trays = ams[0]["tray"]
    assert [tray["slot"] for tray in trays] == ["T1A", "T1B", "T1C", "T1D"]  # external spool holder is vt_tray
    assert trays[1] == {
        "id": 1,
        "slot": "T1B",
        "tray_type": "PETG",
        "tray_sub_brands": "Acme PETG HF",
        "tray_color": "#F75403",
        "remain": 40,
        "active": True,
        "state": 11,
        "tray_uuid": "T1B",
        "tag_uid": "",
        "vendor": "Acme",
    }
    assert trays[2]["tray_color"] == "#B1BEC6"
    assert trays[2]["active"] is False
    assert trays[0]["tray_type"] == "" and trays[0]["tray_color"] is None and trays[0]["state"] == 9
    # Empty slots have no RFID level; must stay an int for AMSTray (None caused a 503 on /status).
    assert trays[0]["remain"] == -1 and trays[3]["remain"] == -1
    assert client.state.tray_now == 1
    cfs = client.state.raw_data["cfs"]
    assert cfs["type"] == "k2_openhost_cfs"
    assert cfs["active_slots"] == ["T1B"]
    assert cfs["print_mapping"]["map"] == {"0": 1}
    # External spool holder is exposed like a Bambu external spool, empty here.
    assert client.state.raw_data["vt_tray"] == [
        {
            "id": 254,
            "tray_type": "",
            "tray_sub_brands": "",
            "tray_color": None,
            "remain": -1,
            "tray_uuid": "",
            "tag_uid": "",
        }
    ]


def test_moonraker_k2_openhost_loaded_external_spool_is_vt_tray():
    status = _k2_openhost_cfs_status()
    box = status["box"]
    box["loaded_slot"] = 4
    box["slots"][1]["loaded"] = False
    box["slots"][4].update(loaded=True, material="PLA", color="#0A2989", name="Acme PLA")
    client = MoonrakerPrinterClient("http://k2.local:7125", printer_model="K2")

    client._apply_creality_cfs_box(status)

    vt = client.state.raw_data["vt_tray"][0]
    assert (vt["id"], vt["tray_type"], vt["tray_color"], vt["tray_sub_brands"]) == (254, "PLA", "#0A2989", "Acme PLA")
    assert client.state.tray_now == 254
    assert not any(tray["active"] for tray in client.state.raw_data["ams"][0]["tray"])


def test_moonraker_k2_openhost_without_boxes_groups_slots_by_four():
    status = _k2_openhost_cfs_status()
    del status["box"]["boxes"]
    del status["box_cfs_runtime"]
    client = MoonrakerPrinterClient("http://k2.local:7125", printer_model="K2")

    client._apply_creality_cfs_box(status)

    assert [unit["id"] for unit in client.state.raw_data["ams"]] == [0]
    assert len(client.state.raw_data["ams"][0]["tray"]) == 4


def test_moonraker_k2_openhost_progress_and_cfs_through_status_poll(monkeypatch):
    client = MoonrakerPrinterClient("http://k2.local:7125", printer_model="K2")
    base_status = {
        "print_stats": {"state": "printing", "filename": "part.gcode", "print_duration": 666.0},
        "virtual_sdcard": {"progress": 0.0066, "file_position": 467581, "file_size": 70225773},
        "display_status": {"progress": 0.03},
        "extruder": {"temperature": 245.0, "target": 245.0},
        "heater_bed": {"temperature": 70.0, "target": 70.0},
    }
    monkeypatch.setattr(client, "_query_objects", lambda object_names: dict(base_status))
    monkeypatch.setattr(client, "_query_cfs_status", lambda *args, **kwargs: _k2_openhost_cfs_status())
    monkeypatch.setattr(client, "_query_fan_status", lambda *args, **kwargs: {})
    monkeypatch.setattr(client, "_available_objects", lambda: [])

    assert client.request_status_update() is True

    # Same 0-100 scale as other Klipper printers (display_status 0.03 -> 3%).
    assert client.state.progress == 3.0
    assert len(client.state.raw_data["ams"][0]["tray"]) == 4


def test_moonraker_k2_openhost_never_sends_creality_m8200(monkeypatch):
    client = MoonrakerPrinterClient("http://k2.local:7125", printer_model="K2")
    client._apply_creality_cfs_box(_k2_openhost_cfs_status())
    sent: list[str] = []
    posts: list[tuple[str, dict]] = []
    monkeypatch.setattr(client, "send_gcode", lambda script: sent.append(script) or True)
    monkeypatch.setattr(client, "_post", lambda path, payload: posts.append((path, payload)) or {})

    assert client.ams_load_filament(2) is False
    assert client.ams_unload_filament(1) is False
    assert client.start_print("part.gcode", ams_mapping=[2]) is True
    assert sent == []
    assert posts == [("printer/print/start", {"filename": "part.gcode"})]


def _ace_pro_status():
    """Anonymized `ace` + `ace_instance_0` of the acepro-any-klipper driver (ACE Pro on a Sovol SV08)."""
    return {
        "ace": {
            "ace_instances": 1,
            "current_index": 1,
            "lanes": [
                {"lane": "0", "material": "", "filament_name": "", "color": ""},
                {
                    "lane": "1",
                    "material": "PETG-CF",
                    "filament_name": "PETG-CF",
                    "color": "#000000",
                    "nozzle_temp": 250,
                },
                {"lane": "2", "material": "", "filament_name": "", "color": ""},
                {"lane": "3", "material": "PP", "filament_name": "PP", "color": "#1A2B3C", "nozzle_temp": 240},
            ],
            "filaments": {"GEN-PLA": {"id": "GEN-PLA", "material": "PLA"}},
        },
        "ace_instance_0": {
            "status": "ready",
            "dryer_status": {"status": "drying", "target_temp": 55, "duration": 360, "remain_time": 20236},
            "temp": 55,
            "slots": [
                {"index": 0, "tool": 0, "status": "ready", "color": [0, 0, 0], "material": "Unknown", "temp": 0},
                {"index": 1, "tool": 1, "status": "ready", "color": [0, 0, 0], "material": "PETG-CF", "temp": 250},
                {
                    "index": 2,
                    "tool": 2,
                    "status": "ready",
                    "color": [242, 101, 34],
                    "material": "PLA",
                    "rfid": True,
                    "brand": "Acme",
                    "custom_name": "Acme PLA Basic",
                    "temp": 0,
                },
                {"index": 3, "tool": 3, "status": "ready", "color": [0, 0, 0], "material": "PP", "temp": 240},
            ],
            "input_presence": [0, 1, 1, 1],
            "model": "Anycubic Color Engine Pro",
            "firmware": "CV1.0.0",
        },
    }


def test_moonraker_maps_ace_pro_slots_to_ams_shape():
    client = MoonrakerPrinterClient("http://sv08.local:7125", printer_model="SV08")
    status = _ace_pro_status()

    client._apply_ace_pro(status)

    (unit,) = client.state.raw_data["ams"]
    assert (unit["id"], unit["name"], unit["temp"], unit["humidity"]) == (0, "ACE Pro 1", 55, None)
    # Drying as on Bambu: minutes left, status 2.
    assert (unit["dry_time"], unit["dry_status"], unit["sw_ver"]) == (337, 2, "CV1.0.0")
    trays = unit["tray"]
    assert [tray["slot"] for tray in trays] == ["T0", "T1", "T2", "T3"]
    # Nothing known about slot 0: no material, and no colour even if the driver says black; no spool in it.
    assert (trays[0]["tray_type"], trays[0]["tray_color"], trays[0]["state"]) == ("", None, 9)
    assert trays[1] == {
        "id": 1,
        "slot": "T1",
        "tray_type": "PETG-CF",
        "tray_sub_brands": "PETG-CF",
        "tray_color": "#000000",
        "remain": -1,
        "active": True,
        "state": 11,
        "tray_uuid": "",
        "tag_uid": "",
        "vendor": "",
        "nozzle_temp_min": 250,
        "nozzle_temp_max": 250,
    }
    # RFID spool: the colour the ACE read, the brand and name from the tag.
    assert (trays[2]["tray_color"], trays[2]["vendor"], trays[2]["tray_sub_brands"]) == (
        "#F26522",
        "Acme",
        "Acme PLA Basic",
    )
    # A colour set on the lane wins over the driver's default black.
    assert trays[3]["tray_color"] == "#1A2B3C"
    assert client.state.tray_now == 1
    assert "filaments" not in status["ace"]  # the driver's filament library is not kept as printer state

    from backend.app.services.printer_manager import printer_state_to_dict

    broadcast = printer_state_to_dict(client.state)["ams"][0]
    assert (broadcast["name"], broadcast["dry_time"], broadcast["module_type"]) == ("ACE Pro 1", 337, "ace_pro")


def test_moonraker_ace_pro_shows_the_driver_spool_remaining():
    status = _ace_pro_status()
    # Shape of `ace.spool_remaining` (driver's estimate, keyed by tool); no entry for tool 0 and 3.
    status["ace"]["spool_remaining"] = {
        "1": {"total_m": 325.0, "remaining_m": 130.3, "remaining_g": 399, "percent": 40.1, "source": "klipper"},
        "2": {"total_m": 330.0, "remaining_m": 330.0, "remaining_g": 985, "percent": 100.0, "source": "klipper"},
    }
    client = MoonrakerPrinterClient("http://sv08.local:7125", printer_model="SV08")

    client._apply_ace_pro(status)

    trays = client.state.raw_data["ams"][0]["tray"]
    assert [tray["remain"] for tray in trays] == [-1, 40, 100, -1]


def test_moonraker_ace_pro_drying_commands(monkeypatch):
    client = MoonrakerPrinterClient("http://sv08.local:7125", printer_model="SV08")
    client._apply_ace_pro(_ace_pro_status())
    sent: list[str] = []
    monkeypatch.setattr(client, "send_gcode", lambda script: sent.append(script) or True)

    assert client.send_drying_command(0, 55, 4, mode=1, filament="PETG", rotate_tray=True) is True
    assert client.send_drying_command(0, 0, 0, mode=0) is True
    # Not an ACE Pro unit: nothing is sent.
    assert client.send_drying_command(1, 55, 4) is False

    assert sent == ["ACE_START_DRYING INSTANCE=0 TEMP=55 DURATION=240", "ACE_STOP_DRYING INSTANCE=0"]
    assert client.state.raw_data["ams"][0]["dry_max_temp"] == 65


def _ace_pro_client_for_print(monkeypatch):
    client = MoonrakerPrinterClient("http://sv08.local:7125", printer_model="SV08")
    client._apply_ace_pro(_ace_pro_status())
    calls: list[tuple[str, object]] = []
    monkeypatch.setattr(client, "send_gcode", lambda script: calls.append(("gcode", script)) or True)
    monkeypatch.setattr(client, "_post", lambda path, payload: calls.append((path, payload)) or {})
    return client, calls


@pytest.mark.parametrize(
    ("ams_mapping", "command"),
    [
        # Filament 1 (sliced T0) from slot T2, filament 3 (T2) from slot T0; filament 2 unused.
        ([2, -1, 0], 'ACE_SET_TOOL_MAP MAP=0:2,2:0 FILE="models/cube.gcode"'),
        # Every filament on its own slot: recorded as "print as sliced" for this file.
        ([0, 1], 'ACE_SET_TOOL_MAP MAP=0:0,1:1 FILE="models/cube.gcode"'),
    ],
)
def test_moonraker_start_print_sets_ace_pro_tool_map_first(monkeypatch, ams_mapping, command):
    client, calls = _ace_pro_client_for_print(monkeypatch)

    assert client.start_print("models/cube.gcode", ams_mapping=ams_mapping) is True

    assert calls == [("gcode", command), ("printer/print/start", {"filename": "models/cube.gcode"})]


def test_moonraker_start_print_ace_pro_without_mapping_prints_as_sliced(monkeypatch):
    client, calls = _ace_pro_client_for_print(monkeypatch)

    assert client.start_print("models/cube.gcode") is True

    assert calls == [("printer/print/start", {"filename": "models/cube.gcode"})]


def test_moonraker_start_print_refuses_a_mapping_outside_the_ace_pro(monkeypatch):
    client, calls = _ace_pro_client_for_print(monkeypatch)

    assert client.start_print("models/cube.gcode", ams_mapping=[5]) is False

    assert calls == []  # nothing sent, the print doesn't start with the wrong spool


def _print_info(ok: bool, filename: str = "models/cube.gcode") -> dict:
    """Shape of the driver's ace.print_info (values made up)."""
    row = {"tool": 0, "material": "ABS", "name": "Generic ABS", "color": "#FFFFFF", "slot": 2}
    row |= {"slot_material": "PLA", "slot_color": "#F26522", "source": "auto", "reason": None, "color_differs": True}
    error = "" if ok else "ACE: no ready slot with the right material (T0 ABS). Load the right spool, then start again"
    return {"filename": filename, "tools": [row], "ok": ok, "error": error, "has_slicer_data": True}


@pytest.mark.parametrize("ok", [True, False])
def test_moonraker_start_print_asks_ace_print_info_first(monkeypatch, ok):
    client, calls = _ace_pro_client_for_print(monkeypatch)
    client.state.raw_data["ace"] = {"ace_pro_enabled": True, "print_info": {}}  # a driver with ACE_PRINT_INFO
    asked: list[str] = []
    reply = {"status": {"ace": {"print_info": _print_info(ok)}}}
    monkeypatch.setattr(client, "_get", lambda path, **kwargs: asked.append(path) or reply)

    assert client.start_print("models/cube.gcode", ams_mapping=[2]) is ok

    assert calls[0] == ("gcode", 'ACE_PRINT_INFO FILENAME="models/cube.gcode" MAP=0:2')
    assert asked == ["printer/objects/query?ace=print_info"]
    if ok:
        assert calls[1:] == [
            ("gcode", 'ACE_SET_TOOL_MAP MAP=0:2 FILE="models/cube.gcode"'),
            ("printer/print/start", {"filename": "models/cube.gcode"}),
        ]
        assert client.start_refusal is None
    else:
        assert calls[1:] == []  # not sent: the start macro would stop it
        assert client.start_refusal.startswith("ACE: no ready slot with the right material (T0 ABS)")


def test_moonraker_start_print_ignores_print_info_of_another_file(monkeypatch):
    client, calls = _ace_pro_client_for_print(monkeypatch)
    client.state.raw_data["ace"] = {"ace_pro_enabled": True, "print_info": {}}
    reply = {"status": {"ace": {"print_info": _print_info(False, filename="other.gcode")}}}
    monkeypatch.setattr(client, "_get", lambda path, **kwargs: reply)

    assert client.start_print("models/cube.gcode") is True
    assert calls[-1] == ("printer/print/start", {"filename": "models/cube.gcode"})


@pytest.mark.parametrize(
    ("spool", "tray_type", "tray_color"),
    [
        (
            {"material": "PETG", "color": [16, 32, 48], "name": "Generic PETG", "status": "ready", "tool": 4},
            "PETG",
            "#102030",
        ),
        ({"material": "PETG", "color": [16, 32, 48], "name": "", "status": "empty", "tool": 4}, "", None),  # not set
    ],
)
def test_moonraker_ace_pro_off_is_a_single_spool_printer(monkeypatch, spool, tray_type, tray_color):
    status = _ace_pro_status()
    status["ace"] |= {"ace_pro_enabled": False, "external_spool": spool}
    client = MoonrakerPrinterClient("http://sv08.local:7125", printer_model="SV08")
    client._apply_ace_pro(status)

    raw = client.state.raw_data
    assert (raw["ams"], raw["single_spool"], client.state.tray_now) == ([], True, 254)
    assert (raw["vt_tray"][0]["tray_type"], raw["vt_tray"][0]["tray_color"]) == (tray_type, tray_color)

    # No tool map with the ACE off: the file prints on the one spool.
    calls: list[tuple[str, object]] = []
    monkeypatch.setattr(client, "send_gcode", lambda script: calls.append(("gcode", script)) or True)
    monkeypatch.setattr(client, "_post", lambda path, payload: calls.append((path, payload)) or {})
    assert client.start_print("models/cube.gcode", ams_mapping=[254]) is True
    assert calls == [("printer/print/start", {"filename": "models/cube.gcode"})]


def test_moonraker_ace_pro_tool_map_leaves_out_a_file_name_klipper_would_cut(monkeypatch):
    client, calls = _ace_pro_client_for_print(monkeypatch)

    assert client.start_print("models/cube #2.gcode", ams_mapping=[3]) is True

    assert calls[0] == ("gcode", "ACE_SET_TOOL_MAP MAP=0:3")


def test_moonraker_ace_pro_nothing_loaded_and_not_drying():
    status = _ace_pro_status()
    status["ace"]["current_index"] = -1
    status["ace_instance_0"]["dryer_status"] = {"status": "stop", "remain_time": 0}
    client = MoonrakerPrinterClient("http://sv08.local:7125", printer_model="SV08")

    client._apply_ace_pro(status)

    unit = client.state.raw_data["ams"][0]
    assert (unit["dry_time"], unit["dry_status"]) == (0, 0)
    assert not any(tray["active"] for tray in unit["tray"])
    assert client.state.tray_now == 255


def test_moonraker_ace_pro_through_status_poll(monkeypatch):
    client = MoonrakerPrinterClient("http://sv08.local:7125", printer_model="SV08")
    queried: list[list[str]] = []

    def fake_query(object_names):
        queried.append(list(object_names))
        if "ace" in object_names:
            return _ace_pro_status()
        return {"print_stats": {"state": "standby"}, "extruder": {"temperature": 25.0, "target": 0.0}}

    monkeypatch.setattr(client, "_query_objects", fake_query)
    monkeypatch.setattr(client, "_query_fan_status", lambda *args, **kwargs: {})
    monkeypatch.setattr(client, "_available_objects", lambda: ["ace", "ace_state", "ace_instance_0", "extruder"])

    assert client.request_status_update() is True

    assert ["ace", "ace_instance_0"] in queried
    assert [tray["tray_type"] for tray in client.state.raw_data["ams"][0]["tray"]] == ["", "PETG-CF", "PLA", "PP"]


def test_moonraker_without_ace_pro_has_no_ams(monkeypatch):
    client = MoonrakerPrinterClient("http://sv08.local:7125", printer_model="SV08")
    monkeypatch.setattr(client, "_query_objects", lambda object_names: {"print_stats": {"state": "standby"}})
    monkeypatch.setattr(client, "_query_fan_status", lambda *args, **kwargs: {})
    monkeypatch.setattr(client, "_available_objects", lambda: ["extruder"])

    assert client.request_status_update() is True

    assert "ams" not in client.state.raw_data


def test_moonraker_connect_stores_discovered_webcams(monkeypatch):
    client = MoonrakerPrinterClient("http://printer.local:7125")

    def fake_get(path, *, base_url=None):
        if path == "server/info":
            return {"klippy_state": "ready"}
        if path == "server/webcams/list":
            return {
                "webcams": [
                    {
                        "name": "Cam",
                        "enabled": True,
                        "service": "mjpegstreamer",
                        "stream_url": "/webcam/?action=stream",
                        "snapshot_url": "/webcam/?action=snapshot",
                    }
                ]
            }
        raise AssertionError(path)

    monkeypatch.setattr(client, "_get", fake_get)
    monkeypatch.setattr(client, "request_status_update", lambda: True)

    client.connect()

    assert client.webcams[0]["stream_url"] == "http://printer.local/webcam/?action=stream"
    assert client.webcams[0]["snapshot_url"] == "http://printer.local/webcam/?action=snapshot"


def test_moonraker_connect_survives_webcam_discovery_failure(monkeypatch):
    client = MoonrakerPrinterClient("http://printer.local:7125")

    def fake_get(path, *, base_url=None):
        if path == "server/info":
            return {"klippy_state": "ready"}
        raise RuntimeError("webcams endpoint missing")

    monkeypatch.setattr(client, "_get", fake_get)
    monkeypatch.setattr(client, "request_status_update", lambda: True)

    client.connect()

    assert client.state.connected is True
    assert client.webcams == []


def test_effective_camera_uses_moonraker_webcam_unless_manual_camera_set(monkeypatch):
    from types import SimpleNamespace

    from backend.app.services import elegoo_camera
    from backend.app.services.printer_manager import printer_manager

    client = MoonrakerPrinterClient("http://printer.local:7125")
    client.webcams = [
        {
            "name": "Cam",
            "stream_url": "http://printer.local/webcam/?action=stream",
            "snapshot_url": "http://printer.local/webcam/?action=snapshot",
            "camera_type": "mjpeg",
            "enabled": True,
        }
    ]
    monkeypatch.setattr(printer_manager, "get_client", lambda printer_id: client if printer_id == 7 else None)
    printer = SimpleNamespace(id=7, provider="klipper", external_camera_enabled=False, external_camera_url=None)

    source = elegoo_camera.get_effective_camera_source(printer)
    assert (source.enabled, source.url, source.snapshot_url, source.derived) == (
        True,
        "http://printer.local/webcam/?action=stream",
        "http://printer.local/webcam/?action=snapshot",
        True,
    )

    printer.external_camera_enabled = True
    printer.external_camera_url = "http://camera.local/stream"
    assert elegoo_camera.get_effective_camera_source(printer).url == "http://camera.local/stream"

    unconnected = SimpleNamespace(id=8, provider="klipper", external_camera_enabled=False, external_camera_url=None)
    assert elegoo_camera.get_effective_camera_source(unconnected).enabled is False


def _thumbnail_metadata(prefix=".thumbs/part"):
    return {
        "filename": "part.gcode",
        "thumbnails": [
            {"width": 32, "height": 32, "size": 793, "relative_path": f"{prefix}-32x32.png"},
            {"width": 400, "height": 400, "size": 20000, "relative_path": f"{prefix}-400x400.png"},
            {"width": 300, "height": 300, "size": 10191, "relative_path": f"{prefix}-300x300.png"},
            {"width": 96, "height": 96, "size": 2089, "relative_path": f"{prefix}-96x96.png"},
        ],
    }


def test_moonraker_get_thumbnail_downloads_largest_up_to_300px(monkeypatch):
    import httpx

    client = MoonrakerPrinterClient("http://printer.local:7125")
    queried: list[str] = []
    fetched: list[str] = []
    monkeypatch.setattr(client, "_get", lambda path: queried.append(path) or _thumbnail_metadata())

    def fake_http_get(url, **kwargs):
        fetched.append(url)
        return httpx.Response(200, content=b"PNG", request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", fake_http_get)

    assert client.get_thumbnail("/models/my part.gcode") == b"PNG"
    assert queried == ["server/files/metadata?filename=models/my%20part.gcode"]
    # relative_path is relative to the gcode's directory.
    assert fetched == ["http://printer.local:7125/server/files/gcodes/models/.thumbs/part-300x300.png"]


def test_moonraker_get_thumbnail_returns_none_without_thumbnails(monkeypatch):
    client = MoonrakerPrinterClient("http://printer.local:7125")
    monkeypatch.setattr(client, "_get", lambda path: {"filename": "part.gcode", "thumbnails": []})

    assert client.get_thumbnail("part.gcode") is None


async def test_provider_file_thumbnail_is_cached_and_404s_without_image():
    from fastapi import HTTPException

    from backend.app.api.routes import printers as printer_routes

    calls: list[str] = []

    class FakeClient:
        def get_thumbnail(self, path):
            calls.append(path)
            return b"PNG" if path == "part.gcode" else None

    printer_routes._provider_thumb_cache.clear()
    assert await printer_routes._provider_file_thumbnail(1, FakeClient(), "part.gcode") == b"PNG"
    assert await printer_routes._provider_file_thumbnail(1, FakeClient(), "part.gcode") == b"PNG"
    for _ in range(2):
        with pytest.raises(HTTPException) as exc:
            await printer_routes._provider_file_thumbnail(1, FakeClient(), "plain.gcode")
        assert exc.value.status_code == 404
    assert calls == ["part.gcode", "plain.gcode"]

    with pytest.raises(HTTPException) as exc:
        await printer_routes._provider_file_thumbnail(1, object(), "part.gcode")
    assert exc.value.status_code == 404
    printer_routes._provider_thumb_cache.clear()


def test_moonraker_status_fills_layers_and_time_left_from_the_file_metadata(monkeypatch):
    """A K2 print of Orca G-code: no SET_PRINT_STATS_INFO, so layers and the estimate come from the metadata."""
    client = MoonrakerPrinterClient("http://moonraker.local:7125", printer_model="Creality K2 Pro")
    status = {
        "print_stats": {
            "state": "printing",
            "filename": "Part-plate-2__1a2b3c4d.gcode",
            "print_duration": 600.0,
            "info": {"total_layer": None, "current_layer": None},
        },
        "virtual_sdcard": {"progress": 0.01},
    }
    monkeypatch.setattr(client, "_query_objects", lambda names: status)
    monkeypatch.setattr(client, "_available_objects", lambda: [])
    monkeypatch.setattr(client, "_query_fan_status", lambda *args, **kwargs: {})
    monkeypatch.setattr(client, "_query_cfs_status", lambda *args, **kwargs: {})
    monkeypatch.setattr(client, "_query_snapmaker_u1_status", lambda *args, **kwargs: {})
    asked: list[str] = []

    def fake_get(path, **kwargs):
        asked.append(path)
        return {"estimated_time": 28303, "layer_count": 107}

    monkeypatch.setattr(client, "_get", fake_get)
    assert client.request_status_update() is True
    assert (client.state.total_layers, client.state.remaining_time) == (107, (28303 - 600) // 60)
    client.request_status_update()
    assert asked == ["server/files/metadata?filename=Part-plate-2__1a2b3c4d.gcode"]  # once per file

    # Layers reported by the print win.
    status["print_stats"]["info"] = {"total_layer": 50, "current_layer": 3}
    client.request_status_update()
    assert (client.state.layer_num, client.state.total_layers) == (3, 50)


def test_moonraker_print_ended_by_a_klipper_disconnect_is_a_failure(monkeypatch):
    """The K2 case: Klipper dropped at the start of a print, came back in standby; Moonraker's history says why."""
    client = MoonrakerPrinterClient("http://moonraker.local:7125", printer_model="Creality K2 Pro")
    ended: list[dict] = []
    client.on_print_complete = ended.append
    history = {"jobs": [{"job_id": "0006A1", "status": "klippy_disconnect"}]}
    monkeypatch.setattr(client, "_get", lambda path, **kwargs: history if path.startswith("server/history") else {})

    def end_with(history_status):
        history["jobs"] = [{"job_id": "0006A1", "status": history_status}] if history_status else []
        client.state.state, client.state.progress = "IDLE", 0.0
        client._emit_status_callbacks("RUNNING")
        return ended[-1]["status"]

    assert end_with("klippy_disconnect") == "failed"
    assert end_with("error") == "failed"
    assert end_with("cancelled") == "stopped"
    assert end_with(None) == "stopped"  # no history: as before


def _start_that_errors(monkeypatch, job: dict):
    """An SV08 told to print a file, then pushing print_stats in error before any 'printing'."""
    client = MoonrakerPrinterClient("http://moonraker.local:7125", printer_model="Sovol SV08")
    client.state.state = "IDLE"
    started: list[dict] = []
    ended: list[dict] = []
    asked: list[str] = []
    client.on_print_start = started.append
    client.on_print_complete = ended.append
    monkeypatch.setattr(client, "request_status_update", lambda: True)
    monkeypatch.setattr(client, "_post", lambda path, payload: {})
    monkeypatch.setattr(client, "_get", lambda path, **kwargs: asked.append(path) or {"jobs": [job]})
    assert client.start_print("Part__1a2b3c4d.gcode") is True
    message = "ACE: no ready slot with the right material for T0 (ABS)"
    client.state.state = "FAILED"
    client.state.raw_data = {"print_stats": {"state": "error", "filename": "Part__1a2b3c4d.gcode", "message": message}}
    client._emit_status_callbacks("IDLE")
    return client, started, ended, asked


def test_moonraker_print_that_errors_before_printing_is_a_failed_print(monkeypatch):
    """The SV08 ACE macro refuses a file whose material no slot holds, before heating: a failed print."""
    job = {"filename": "Part__1a2b3c4d.gcode", "status": "error", "start_time": time.time()}
    client, started, ended, asked = _start_that_errors(monkeypatch, job)
    assert (len(started), ended, client.start_failed) == (1, [], True)

    client._emit_status_callbacks("FAILED")
    assert ended == []  # too soon: the start's archive goes first
    client._current_print_started_at -= 5
    client._emit_status_callbacks("FAILED")
    assert [e["status"] for e in ended] == ["failed"]
    assert ended[0]["raw_data"]["print_stats"]["message"].startswith("ACE: no ready slot")

    client._emit_status_callbacks("FAILED")  # still in error: nothing more, no more history reads
    assert (len(started), len(ended), len(asked)) == (1, 1, 1)


@pytest.mark.parametrize(
    "job",
    [
        {"filename": "Part__1a2b3c4d.gcode", "status": "error", "start_time": time.time() - 600},  # an older error
        {"filename": "Other__9f8e7d6c.gcode", "status": "error", "start_time": time.time()},  # another file
        {"filename": "Part__1a2b3c4d.gcode", "status": "in_progress", "start_time": time.time()},
    ],
)
def test_moonraker_error_that_is_not_the_new_print_does_not_start_one(monkeypatch, job):
    client, started, ended, asked = _start_that_errors(monkeypatch, job)
    client._emit_status_callbacks("FAILED")  # within 2 s of the last read: history is not asked again
    assert (started, ended, client.start_failed, len(asked)) == ([], [], False, 1)
    client._start_check = ("Part__1a2b3c4d.gcode", time.time() - 300)  # past the window: no more reads
    client._start_check_polled_at = 0.0
    client._emit_status_callbacks("FAILED")
    assert (client._start_check, len(asked)) == (None, 1)


def test_moonraker_tuning_bed_mesh_and_versions(monkeypatch):
    client = MoonrakerPrinterClient("http://moonraker.local:7125", printer_model="Sovol Zero")
    # Shapes of real replies (values made up, matrix cut to 2x2).
    status = {
        "print_stats": {"state": "printing", "filename": "part.gcode"},
        "gcode_move": {"extrude_factor": 0.95, "speed_factor": 1.0},
        "extruder": {"temperature": 220.0, "target": 220.0, "pressure_advance": 0.044, "smooth_time": 0.04},
    }
    mesh = {
        "bed_mesh": {
            "profile_name": "default",
            "mesh_min": [20.0, 20.0],
            "mesh_max": [132.0, 140.0],
            "probed_matrix": [[0.012, -0.034], [0.051, 0.0]],
            "mesh_matrix": [[0.0]],
            "profiles": {"default": {"points": []}, "pla": {"points": []}},
        }
    }
    monkeypatch.setattr(client, "_query_objects", lambda names: mesh if names == ["bed_mesh"] else status)
    monkeypatch.setattr(client, "_available_objects", lambda: [])
    monkeypatch.setattr(client, "_query_fan_status", lambda *args, **kwargs: {})
    monkeypatch.setattr(client, "_query_cfs_status", lambda *args, **kwargs: {})
    monkeypatch.setattr(client, "_query_snapmaker_u1_status", lambda *args, **kwargs: {})
    monkeypatch.setattr(client, "_print_file_metadata", lambda filename: {})
    sent: list[str] = []
    monkeypatch.setattr(client, "send_gcode", lambda s: sent.append(s) or True)
    infos = {
        "printer/info": {"software_version": "v0.13.0-733-g0499b303-dirty", "hostname": "printer"},
        "server/info": {"moonraker_version": "v0.10.0-31-gd5ee171", "api_version_string": "1.5.0"},
    }
    monkeypatch.setattr(client, "_get", lambda path, **kwargs: infos[path])

    client.request_status_update()
    assert client.state.klipper_tuning == {"flow": 95, "pressure_advance": 0.044, "smooth_time": 0.04}

    assert client.set_flow(105) and client.set_pressure_advance(0.05)
    with pytest.raises(ValueError):
        client.set_flow(10)
    with pytest.raises(ValueError):
        client.set_pressure_advance(2)
    assert client.calibrate_bed_mesh()
    assert sent == ["M221 S105", "SET_PRESSURE_ADVANCE ADVANCE=0.0500", "G28\nBED_MESH_CALIBRATE"]

    assert client.bed_mesh() == {
        "profile_name": "default",
        "mesh_min": [20.0, 20.0],
        "mesh_max": [132.0, 140.0],
        "probed_matrix": [[0.012, -0.034], [0.051, 0.0]],
        "profiles": ["default", "pla"],
    }
    assert client.versions() == {
        "klipper": "v0.13.0-733-g0499b303-dirty",
        "moonraker": "v0.10.0-31-gd5ee171",
        "api": "1.5.0",
        "hostname": "printer",
    }


def _klipper_controls_client(monkeypatch, available: list[str], status: dict):
    client = MoonrakerPrinterClient("http://moonraker.local:7125", printer_model="Creality K2 Pro")
    monkeypatch.setattr(
        client, "_query_objects", lambda names: {n: status[n] for n in names if n in status} or {"print_stats": {}}
    )
    monkeypatch.setattr(client, "_available_objects", lambda: available)
    monkeypatch.setattr(client, "_query_fan_status", lambda *args, **kwargs: {})
    monkeypatch.setattr(client, "_query_cfs_status", lambda *args, **kwargs: {})
    monkeypatch.setattr(client, "_query_snapmaker_u1_status", lambda *args, **kwargs: {})
    sent: list[str] = []
    monkeypatch.setattr(client, "send_gcode", lambda script: sent.append(script) or True)
    return client, sent


def test_moonraker_chamber_heater_is_read_and_set_with_the_printers_m141(monkeypatch):
    from backend.app.services.printer_manager import printer_state_to_dict

    available = ["heater_generic chamber_heater", "gcode_macro M141", "temperature_fan chamber_fan"]
    status = {"heater_generic chamber_heater": {"temperature": 32.9, "target": 45.0, "power": 0.6}}
    client, sent = _klipper_controls_client(monkeypatch, available, status)
    asked: list[str] = []

    def fake_get(path, **kwargs):
        asked.append(path)
        return {"status": {"configfile": {"settings": {"heater_generic chamber_heater": {"max_temp": 80.0}}}}}

    monkeypatch.setattr(client, "_get", fake_get)
    assert client.request_status_update() is True
    temps = client.state.temperatures
    assert (temps["chamber"], temps["chamber_target"], temps["chamber_heating"], temps["chamber_max"]) == (
        32.9,
        45.0,
        True,
        80.0,
    )
    client.request_status_update()
    assert [p for p in asked if "configfile" in p] == ["printer/objects/query?configfile=settings"]  # read once
    # Not a Bambu chamber model, but a real heater: the card keeps it.
    assert printer_state_to_dict(client.state, 1, "Creality K2 Pro")["temperatures"]["chamber"] == 32.9

    assert client.set_chamber_temperature(50) is True
    assert sent == ["M141 S50"]  # the printer's M141 also runs the chamber fans
    with pytest.raises(ValueError, match="0-80"):
        client.set_chamber_temperature(90)
    available.remove("gcode_macro M141")
    assert client.set_chamber_temperature(0) is True
    assert sent[-1] == "SET_HEATER_TEMPERATURE HEATER=chamber_heater TARGET=0"


def test_moonraker_without_a_chamber_heater_shows_no_chamber(monkeypatch):
    """An SV08-like printer: sensors only, no heater_generic."""
    from backend.app.services.printer_manager import printer_state_to_dict

    client, sent = _klipper_controls_client(monkeypatch, ["temperature_sensor EBB36"], {})
    assert client.request_status_update() is True
    assert "chamber" not in printer_state_to_dict(client.state, 1, "Sovol SV08")["temperatures"]
    with pytest.raises(ValueError, match="no chamber heater"):
        client.set_chamber_temperature(40)
    assert sent == []


def test_moonraker_macros_hide_internal_ones_and_run_only_listed_names(monkeypatch):
    available = [
        "gcode_macro START_PRINT",
        "gcode_macro _START_PRINT_VARS",
        "gcode_macro set_case_leds_on",
        "gcode_macro M141",
        "heater_bed",
    ]
    client, sent = _klipper_controls_client(monkeypatch, available, {})
    assert client.list_macros() == ["M141", "set_case_leds_on", "START_PRINT"]
    assert client.run_macro("set_case_leds_on") is True
    assert sent == ["set_case_leds_on"]
    for name in ("_START_PRINT_VARS", "FIRMWARE_RESTART", "START_PRINT\nM112"):
        with pytest.raises(ValueError):
            client.run_macro(name)
    assert sent == ["set_case_leds_on"]


def test_moonraker_console_reads_the_gcode_store(monkeypatch):
    client = MoonrakerPrinterClient("http://moonraker.local:7125")
    lines = [
        {"message": "M141 S50", "time": 1700000000.0, "type": "command"},
        {"message": "// Chamber heating: heater=50C", "time": 1700000000.1, "type": "response"},
    ]
    asked: list[str] = []
    monkeypatch.setattr(client, "_get", lambda path, **kwargs: asked.append(path) or {"gcode_store": lines})
    assert client.gcode_store(50) == lines
    assert asked == ["server/gcode_store?count=50"]


def test_moonraker_chamber_without_a_known_limit_still_refuses_a_negative_target(monkeypatch):
    client, sent = _klipper_controls_client(monkeypatch, ["heater_generic chamber_heater"], {})
    monkeypatch.setattr(client, "_get", lambda path, **kwargs: {})  # no max_temp in the config
    with pytest.raises(ValueError, match="≥ 0"):
        client.set_chamber_temperature(-5)
    assert client.set_chamber_temperature(60) is True
    assert sent == ["SET_HEATER_TEMPERATURE HEATER=chamber_heater TARGET=60"]


def _status_poll_client(monkeypatch, status: dict, available: list[str]):
    client = MoonrakerPrinterClient("http://moonraker.local:7125", printer_model="Sovol SV08")
    monkeypatch.setattr(
        client,
        "_query_objects",
        lambda names: {n: status[n] for n in names} if names[0].startswith("filament_") else status,
    )
    monkeypatch.setattr(client, "_available_objects", lambda: available)
    monkeypatch.setattr(client, "_query_fan_status", lambda *args, **kwargs: {})
    monkeypatch.setattr(client, "_query_cfs_status", lambda *args, **kwargs: {})
    monkeypatch.setattr(client, "_query_snapmaker_u1_status", lambda *args, **kwargs: {})
    monkeypatch.setattr(client, "_print_file_metadata", lambda filename: {})
    return client


def test_moonraker_paused_for_filament_runout(monkeypatch):
    # Shape of a real printer with a switch sensor and a disabled motion sensor (names as Klipper gives them).
    status = {
        "webhooks": {"state": "ready", "state_message": "Printer is ready"},
        "print_stats": {"state": "paused", "filename": "part.gcode"},
        "filament_switch_sensor filament_sensor": {"filament_detected": False, "enabled": True},
        "filament_motion_sensor encoder_sensor": {"filament_detected": True, "enabled": False},
    }
    available = ["webhooks", "filament_switch_sensor filament_sensor", "filament_motion_sensor encoder_sensor"]
    client = _status_poll_client(monkeypatch, status, available)

    client.request_status_update()
    assert client.state.state == "PAUSE"
    assert client.state.klipper == {"state": "ready", "message": None, "filament_runout": True}

    # A pause by hand with filament loaded, or a disabled sensor without filament, is no runout.
    status["filament_switch_sensor filament_sensor"] = {"filament_detected": True, "enabled": True}
    status["filament_motion_sensor encoder_sensor"] = {"filament_detected": False, "enabled": False}
    client.request_status_update()
    assert client.state.klipper["filament_runout"] is False


def test_moonraker_klipper_shutdown_is_an_error_with_its_message(monkeypatch):
    status = {
        "webhooks": {
            "state": "shutdown",
            "state_message": "MCU 'mcu' shutdown: Timer too close\nOnce fixed, use FIRMWARE_RESTART",
        },
        "print_stats": {"state": "standby"},
    }
    client = _status_poll_client(monkeypatch, status, ["webhooks"])
    client.request_status_update()
    assert client.state.state == "FAILED"
    assert client.state.klipper["state"] == "shutdown"
    assert client.state.klipper["message"].startswith("MCU 'mcu' shutdown: Timer too close")


def test_moonraker_klippy_not_connected_is_an_error_not_offline(monkeypatch):
    import httpx

    client = MoonrakerPrinterClient("http://moonraker.local:7125", printer_model="Creality K1")
    completed = []
    client.on_print_complete = completed.append
    client._has_status_sample, client._last_state = True, "RUNNING"

    def refused(names):
        request = httpx.Request("GET", "http://moonraker.local:7125/printer/objects/query")
        raise httpx.HTTPStatusError("503", request=request, response=httpx.Response(503, request=request))

    replies = {
        "server/info": {"klippy_state": "error"},
        "printer/info": {"state": "error", "state_message": "Error loading config: Option 'x' is not valid"},
        "server/history/list?limit=1&order=desc": {"jobs": [{"status": "klippy_disconnect"}]},
    }
    monkeypatch.setattr(client, "_query_objects", refused)
    monkeypatch.setattr(client, "_get", lambda path, **kwargs: replies[path])

    assert client.request_status_update() is True
    assert (client.state.connected, client.state.state) == (True, "FAILED")
    assert client.state.klipper == {
        "state": "error",
        "message": "Error loading config: Option 'x' is not valid",
        "filament_runout": False,
    }
    assert [c["status"] for c in completed] == ["failed"]  # the print it was running is a failure

    def down(path, **kwargs):
        raise httpx.ConnectError("down")

    # Moonraker unreachable too: the poll fails and the printer goes offline, as before.
    monkeypatch.setattr(client, "_get", down)
    with pytest.raises(httpx.HTTPStatusError):
        client.request_status_update()


def test_moonraker_emergency_stop_and_firmware_restart_post_to_moonraker(monkeypatch):
    client = MoonrakerPrinterClient("http://moonraker.local:7125")
    posted = []
    monkeypatch.setattr(client, "_post", lambda path, payload: posted.append(path) or {})
    assert client.emergency_stop() and client.firmware_restart()
    assert posted == ["printer/emergency_stop", "printer/firmware_restart"]


# --- fork: print controls guarded by the printer's state (ported from upstream's 868b02fb9 and 50ff85d45) ---


def _client_in(state):
    client = MoonrakerPrinterClient("http://klipper.local:7125")
    client._has_status_sample = True
    client.state.state = state
    return client


def _moonraker_http_400(path):
    request = httpx.Request("POST", f"http://klipper.local:7125/{path}")
    response = httpx.Response(400, request=request, json={"error": {"message": "rejected"}})
    return httpx.HTTPStatusError("400 Bad Request", request=request, response=response)


@pytest.mark.parametrize(
    ("method_name", "state", "expected"),
    [
        ("pause_print", "PAUSE", True),  # already paused
        ("pause_print", "IDLE", False),
        ("pause_print", "FAILED", False),  # Klipper shut down
        ("resume_print", "RUNNING", True),  # already printing
        ("resume_print", "IDLE", False),
        ("stop_print", "IDLE", True),  # nothing to cancel: the queue's stop still succeeds
        ("stop_print", "FINISH", True),
        ("stop_print", "FAILED", True),
    ],
)
def test_moonraker_print_control_outside_its_states_sends_nothing(monkeypatch, method_name, state, expected):
    client = _client_in(state)
    monkeypatch.setattr(client, "_post", lambda path, payload: pytest.fail(f"sent {path}"))
    assert getattr(client, method_name)() is expected


@pytest.mark.parametrize(
    ("method_name", "state", "path"),
    [
        ("pause_print", "RUNNING", "printer/print/pause"),
        ("resume_print", "PAUSE", "printer/print/resume"),
        ("stop_print", "RUNNING", "printer/print/cancel"),
        ("stop_print", "PAUSE", "printer/print/cancel"),
    ],
)
def test_moonraker_print_control_in_its_states_is_sent(monkeypatch, method_name, state, path):
    client = _client_in(state)
    posted = []
    monkeypatch.setattr(client, "_post", lambda p, payload: posted.append(p) or {})
    assert getattr(client, method_name)() is True
    assert posted == [path]


def test_moonraker_print_control_conflict_names_the_state():
    assert MoonrakerPrinterClient("http://klipper.local:7125").print_control_conflict("pause") is None  # no status yet
    assert _client_in("RUNNING").print_control_conflict("pause") is None
    assert "IDLE" in _client_in("IDLE").print_control_conflict("pause")
    assert "RUNNING" in _client_in("RUNNING").print_control_conflict("resume")
    assert "FINISH" in _client_in("FINISH").print_control_conflict("stop")


def test_moonraker_emergency_stop_and_firmware_restart_stay_unguarded(monkeypatch):
    for state in ("IDLE", "FAILED", "PAUSE", "RUNNING"):
        client = _client_in(state)
        posted = []
        monkeypatch.setattr(client, "_post", lambda path, payload, posted=posted: posted.append(path) or {})
        assert client.emergency_stop() and client.firmware_restart()
        assert posted == ["printer/emergency_stop", "printer/firmware_restart"], state


@pytest.mark.parametrize(
    ("method_name", "known_state", "state_after_refresh"),
    [
        ("pause_print", "RUNNING", "PAUSE"),
        ("resume_print", "PAUSE", "RUNNING"),
        ("stop_print", "RUNNING", "IDLE"),
        ("stop_print", "PAUSE", "FAILED"),  # Moonraker's "cancelled" reads FAILED
    ],
)
def test_moonraker_control_400_is_success_only_when_refresh_shows_target_state(
    monkeypatch, method_name, known_state, state_after_refresh
):
    client = _client_in(known_state)
    refreshes = []

    def fake_refresh():
        refreshes.append(True)
        client.state.state = state_after_refresh
        return True

    monkeypatch.setattr(client, "_post", lambda p, payload: (_ for _ in ()).throw(_moonraker_http_400(p)))
    monkeypatch.setattr(client, "request_status_update", fake_refresh)

    assert getattr(client, method_name)() is True
    assert refreshes == [True]


@pytest.mark.parametrize(
    ("method_name", "known_state", "state_after_refresh"),
    [
        ("pause_print", "RUNNING", "RUNNING"),
        ("resume_print", "PAUSE", "PAUSE"),
        ("stop_print", "RUNNING", "RUNNING"),
        ("stop_print", "PAUSE", "PAUSE"),
    ],
)
def test_moonraker_control_400_is_reraised_when_printer_did_not_reach_target(
    monkeypatch, method_name, known_state, state_after_refresh
):
    client = _client_in(known_state)

    def fake_refresh():
        client.state.state = state_after_refresh
        return True

    monkeypatch.setattr(client, "_post", lambda p, payload: (_ for _ in ()).throw(_moonraker_http_400(p)))
    monkeypatch.setattr(client, "request_status_update", fake_refresh)

    with pytest.raises(httpx.HTTPStatusError):
        getattr(client, method_name)()


def test_moonraker_control_400_reraises_original_error_when_refresh_fails(monkeypatch):
    client = _client_in("RUNNING")
    original = _moonraker_http_400("printer/print/pause")

    def fake_refresh():
        raise httpx.ConnectError("printer unreachable")

    monkeypatch.setattr(client, "_post", lambda p, payload: (_ for _ in ()).throw(original))
    monkeypatch.setattr(client, "request_status_update", fake_refresh)

    with pytest.raises(httpx.HTTPStatusError) as caught:
        client.pause_print()
    assert caught.value is original


def test_moonraker_control_non_400_errors_are_not_swallowed(monkeypatch):
    client = _client_in("RUNNING")
    request = httpx.Request("POST", "http://klipper.local:7125/printer/print/pause")
    error = httpx.HTTPStatusError("500", request=request, response=httpx.Response(500, request=request))

    monkeypatch.setattr(client, "_post", lambda p, payload: (_ for _ in ()).throw(error))
    monkeypatch.setattr(
        client, "request_status_update", lambda: pytest.fail("status must not be refreshed for non-400 errors")
    )

    with pytest.raises(httpx.HTTPStatusError):
        client.pause_print()


def test_moonraker_control_400_reads_the_state_from_the_websocket_cache(monkeypatch):
    """Paused from the printer's screen just before our pause: the 400 is checked against the websocket's state."""
    client = _client_in("RUNNING")
    client._ws_objects = ["webhooks", "print_stats", "virtual_sdcard"]
    client._ws_status = {
        "webhooks": {"state": "ready"},
        "print_stats": {"state": "paused", "filename": "part.gcode"},
        "virtual_sdcard": {"progress": 0.5},
    }
    client._ws_live, client._ws_seen = True, time.monotonic()
    http = []
    monkeypatch.setattr(client, "_get", lambda path, **kwargs: http.append(path) or {})
    monkeypatch.setattr(client, "_post", lambda p, payload: (_ for _ in ()).throw(_moonraker_http_400(p)))

    assert client.pause_print() is True
    assert client.state.state == "PAUSE"
    assert not [p for p in http if p.startswith("printer/objects")]  # no HTTP poll: the cache answered
