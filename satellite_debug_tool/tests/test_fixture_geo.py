"""摇摆台 GEO 视线、姿态旋转和阵面方位口径回归。"""

import math

import pytest

from satellite_debug_tool.core.production.fixture_geo import (
    GeoStation,
    MountAngles,
    apply_rotation,
    base_to_ned_rotation,
    beam_direction,
    compose_rotation,
    frd_rotation,
    geo_look,
    panel_normal,
    transpose_rotation,
)


def test_geo_look_matches_firmware_reference_and_level_deck_beam():
    look = geo_look(GeoStation(32.0603, 118.7969, 20.0), 113.0)

    assert look.azimuth_deg == pytest.approx(190.836621, abs=1e-6)
    assert look.elevation_deg == pytest.approx(52.177861, abs=1e-6)
    assert look.visible
    assert math.hypot(*look.direction_ned) == pytest.approx(1.0)

    deck_to_ned = frd_rotation(MountAngles(yaw_deg=190.836621))
    beam = beam_direction(apply_rotation(transpose_rotation(deck_to_ned), look.direction_ned), MountAngles())

    assert math.remainder(beam.azimuth_deg, 360.0) == pytest.approx(0.0, abs=1e-6)
    assert beam.off_axis_deg == pytest.approx(37.822139, abs=1e-6)


@pytest.mark.parametrize(("longitude_deg", "azimuth_deg"), [(30.0, 90.0), (-30.0, 270.0)])
def test_geo_signed_longitude_at_the_equator(longitude_deg, azimuth_deg):
    look = geo_look(GeoStation(0.0, 0.0, 0.0), longitude_deg)

    assert look.azimuth_deg == pytest.approx(azimuth_deg)
    assert look.visible


def test_geo_view_handles_zenith_nadir_horizon_and_longitude_boundary():
    station = GeoStation(0.0, 0.0, 0.0)
    zenith = geo_look(station, 0.0)
    antimeridian_east = geo_look(station, 180.0)
    antimeridian_west = geo_look(station, -180.0)
    horizon_lon = math.degrees(math.acos(6_378_137.0 / 42_164_137.0))
    horizon = geo_look(station, horizon_lon)
    below_horizon = geo_look(station, horizon_lon + 0.1)

    assert zenith.direction_ned == (0.0, 0.0, -1.0)
    assert zenith.azimuth_deg is None
    assert zenith.elevation_deg == 90.0
    assert zenith.visible
    assert antimeridian_east.azimuth_deg is None
    assert antimeridian_east.elevation_deg == pytest.approx(-90.0)
    assert not antimeridian_east.visible
    assert antimeridian_west.direction_ned == pytest.approx(antimeridian_east.direction_ned)
    assert horizon.elevation_deg == pytest.approx(0.0, abs=1e-12)
    assert horizon.visible
    assert below_horizon.elevation_deg < 0.0
    assert not below_horizon.visible


@pytest.mark.parametrize(
    "station_values",
    [(90.1, 0.0, 0.0), (float("nan"), 0.0, 0.0), (0.0, 180.1, 0.0), (0.0, 0.0, float("inf"))],
)
def test_station_rejects_coordinates_outside_geographic_contract(station_values):
    with pytest.raises(ValueError):
        GeoStation(*station_values)


@pytest.mark.parametrize("longitude_deg", [-181.0, 181.0, float("nan")])
def test_geo_look_rejects_invalid_satellite_longitude(longitude_deg):
    with pytest.raises(ValueError, match="satellite longitude"):
        geo_look(GeoStation(0.0, 0.0, 0.0), longitude_deg)


def test_frd_rotation_uses_right_handed_yaw_pitch_roll_order():
    rotation = frd_rotation(MountAngles(roll_deg=90.0, pitch_deg=30.0, yaw_deg=90.0))
    root_three_over_two = math.sqrt(3.0) / 2.0

    assert apply_rotation(rotation, (1.0, 0.0, 0.0)) == pytest.approx((0.0, root_three_over_two, -0.5))
    assert apply_rotation(rotation, (0.0, 1.0, 0.0)) == pytest.approx((0.0, 0.5, root_three_over_two))
    assert apply_rotation(rotation, (0.0, 0.0, 1.0)) == pytest.approx((1.0, 0.0, 0.0))


def test_fit_base_rotation_from_nonzero_center_pose_and_predict_new_deck_pose():
    base_to_ned = frd_rotation(MountAngles(3.0, -4.0, 142.0))
    center_deck_to_base = frd_rotation(MountAngles(-7.0, 12.0, 8.0))
    center_deck_to_ned = compose_rotation(base_to_ned, center_deck_to_base)
    fitted = base_to_ned_rotation(center_deck_to_ned, center_deck_to_base)
    new_deck_to_base = frd_rotation(MountAngles(2.0, 7.0, -5.0))
    predicted = compose_rotation(fitted, new_deck_to_base)
    direction = (0.5, -0.5, -math.sqrt(0.5))

    assert apply_rotation(predicted, direction) == pytest.approx(
        apply_rotation(base_to_ned, apply_rotation(new_deck_to_base, direction))
    )
    assert apply_rotation(transpose_rotation(predicted), apply_rotation(predicted, direction)) == pytest.approx(
        direction
    )


@pytest.mark.parametrize(
    ("direction", "azimuth_deg"),
    [
        ((1.0, 0.0, -1.0), 0.0),
        ((0.0, 1.0, -1.0), 90.0),
        ((-1.0, 0.0, -1.0), 180.0),
        ((0.0, -1.0, -1.0), 270.0),
        ((1.0, -math.tan(math.radians(1.0)), -1.0), 359.0),
    ],
)
def test_flat_panel_uses_deck_forward_and_clockwise_azimuth(direction, azimuth_deg):
    beam = beam_direction(direction, MountAngles())

    assert beam.azimuth_deg == pytest.approx(azimuth_deg)
    assert beam.intrinsic_azimuth_deg == pytest.approx(azimuth_deg)
    assert beam.front_hemisphere


def test_panel_yaw_keeps_deck_azimuth_zero_and_changes_intrinsic_zero():
    mount = MountAngles(yaw_deg=90.0)
    beam = beam_direction((1.0, 0.0, -1.0), mount)

    assert panel_normal(mount) == (0.0, 0.0, -1.0)
    assert beam.azimuth_deg == pytest.approx(0.0)
    assert beam.intrinsic_azimuth_deg == pytest.approx(270.0)
    assert beam.off_axis_deg == pytest.approx(45.0)


def test_panel_pitch_uses_the_projected_deck_forward():
    mount = MountAngles(pitch_deg=-30.0)
    beam = beam_direction((1.0, 0.0, 0.0), mount)

    assert panel_normal(mount) == pytest.approx((0.5, 0.0, -math.sqrt(3.0) / 2.0))
    assert beam.azimuth_deg == pytest.approx(0.0)
    assert beam.off_axis_deg == pytest.approx(60.0)


@pytest.mark.parametrize("pitch_deg", [-90.0, -89.999, 89.999, 90.0])
def test_normal_nearly_along_deck_forward_omits_only_deck_referenced_azimuth(pitch_deg):
    beam = beam_direction((0.0, 1.0, 0.0), MountAngles(pitch_deg=pitch_deg))

    assert beam.azimuth_deg is None
    assert beam.intrinsic_azimuth_deg == pytest.approx(90.0)
    assert beam.off_axis_deg == pytest.approx(90.0)
    assert beam.front_hemisphere


def test_vertical_panel_keeps_azimuth_if_deck_forward_projects_onto_panel():
    mount = MountAngles(roll_deg=90.0)
    beam = beam_direction((1.0, 1.0, 0.0), mount)

    assert panel_normal(mount) == pytest.approx((0.0, 1.0, 0.0))
    assert beam.azimuth_deg == pytest.approx(0.0, abs=1e-12)
    assert beam.off_axis_deg == pytest.approx(45.0)


def test_panel_boresight_back_and_plane_hemisphere_status():
    mount = MountAngles(17.0, -24.0, 52.0)
    normal = panel_normal(mount)
    boresight = beam_direction(normal, mount)
    behind = beam_direction(tuple(-component for component in normal), mount)
    in_plane = beam_direction(apply_rotation(frd_rotation(mount), (1.0, 0.0, 0.0)), mount)

    assert boresight.azimuth_deg is None
    assert boresight.intrinsic_azimuth_deg is None
    assert boresight.off_axis_deg == pytest.approx(0.0, abs=1e-12)
    assert boresight.front_hemisphere
    assert behind.azimuth_deg is None
    assert behind.intrinsic_azimuth_deg is None
    assert behind.off_axis_deg == pytest.approx(180.0)
    assert not behind.front_hemisphere
    assert in_plane.off_axis_deg == pytest.approx(90.0)
    assert in_plane.front_hemisphere


def test_mount_and_beam_reject_invalid_numbers():
    with pytest.raises(ValueError, match="rotation angles must be finite"):
        MountAngles(roll_deg=float("inf"))
    with pytest.raises(ValueError, match="direction must be finite"):
        beam_direction((1.0, float("nan"), 0.0), MountAngles())
    with pytest.raises(ValueError, match="direction must have nonzero length"):
        beam_direction((0.0, 0.0, 0.0), MountAngles())
