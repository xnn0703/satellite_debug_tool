"""摇摆台 GEO 视线和阵面几何，角度统一使用度。"""

from __future__ import annotations

from dataclasses import dataclass
import math


Vector3 = tuple[float, float, float]
Matrix3 = tuple[Vector3, Vector3, Vector3]

# 与固件 beampointing_config.h 的 WGS84 与 GEO 标称参数一致。
_WGS84_SEMI_MAJOR_M = 6_378_137.0
_WGS84_ECCENTRICITY_SQUARED = 0.00669437999014
_GEO_RADIUS_M = _WGS84_SEMI_MAJOR_M + 35_786_000.0
_AXIS_EPSILON = 1e-12
# 平台前向与阵面法线的夹角在约 0.0057° 内时停用该方位零向。
_FORWARD_PROJECTION_MIN = 1e-4


@dataclass(frozen=True)
class GeoStation:
    """测站 WGS84 经纬度和椭球高，东经为正。"""

    lat_deg: float
    lon_deg: float
    altitude_m: float

    def __post_init__(self) -> None:
        if not -90.0 <= self.lat_deg <= 90.0:
            raise ValueError("station latitude is outside [-90, 90]")
        if not -180.0 <= self.lon_deg <= 180.0:
            raise ValueError("station longitude is outside [-180, 180]")
        if not math.isfinite(self.altitude_m):
            raise ValueError("station ellipsoid height must be finite")


@dataclass(frozen=True)
class MountAngles:
    """FRD 约定的 Roll、Pitch、Yaw。"""

    roll_deg: float = 0.0
    pitch_deg: float = 0.0
    yaw_deg: float = 0.0

    def __post_init__(self) -> None:
        if not all(math.isfinite(angle) for angle in (self.roll_deg, self.pitch_deg, self.yaw_deg)):
            raise ValueError("FRD rotation angles must be finite")


@dataclass(frozen=True)
class GeoLook:
    direction_ned: Vector3
    azimuth_deg: float | None
    elevation_deg: float
    visible: bool


@dataclass(frozen=True)
class BeamDirection:
    azimuth_deg: float | None
    off_axis_deg: float
    intrinsic_azimuth_deg: float | None
    front_hemisphere: bool


def _dot(a: Vector3, b: Vector3) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _unit(vector: Vector3) -> Vector3:
    if not all(math.isfinite(value) for value in vector):
        raise ValueError("direction must be finite")
    scale = max(map(abs, vector))
    if scale == 0.0:
        raise ValueError("direction must have nonzero length")
    x, y, z = (value / scale for value in vector)
    norm = math.hypot(x, y, z)
    return (x / norm, y / norm, z / norm)


def _azimuth(forward: float, right: float) -> float:
    angle = math.degrees(math.atan2(right, forward)) % 360.0
    return 0.0 if angle == 360.0 else angle


def geo_look(station: GeoStation, longitude_deg: float) -> GeoLook:
    """由名义 GEO 槽位求站心 NED 单位视线和几何地平线状态。"""

    if not -180.0 <= longitude_deg <= 180.0:
        raise ValueError("satellite longitude is outside [-180, 180]")

    lat = math.radians(station.lat_deg)
    lon = math.radians(station.lon_deg)
    sat_lon = math.radians(longitude_deg)
    sin_lat, cos_lat = math.sin(lat), math.cos(lat)
    sin_lon, cos_lon = math.sin(lon), math.cos(lon)
    prime_vertical = _WGS84_SEMI_MAJOR_M / math.sqrt(
        1.0 - _WGS84_ECCENTRICITY_SQUARED * sin_lat * sin_lat
    )

    # 先取卫星与测站的 ECEF 差矢量，再转到测站的北、东、地基底。
    station_radius = (prime_vertical + station.altitude_m) * cos_lat
    dx = _GEO_RADIUS_M * math.cos(sat_lon) - station_radius * cos_lon
    dy = _GEO_RADIUS_M * math.sin(sat_lon) - station_radius * sin_lon
    dz = -(prime_vertical * (1.0 - _WGS84_ECCENTRICITY_SQUARED) + station.altitude_m) * sin_lat
    x, y, z = _unit((dx, dy, dz))
    meridian = cos_lon * x + sin_lon * y
    north = -sin_lat * meridian + cos_lat * z
    east = -sin_lon * x + cos_lon * y
    down = -cos_lat * meridian - sin_lat * z

    horizontal = math.hypot(north, east)
    return GeoLook(
        direction_ned=(north, east, down),
        azimuth_deg=_azimuth(north, east) if horizontal > _AXIS_EPSILON else None,
        elevation_deg=math.degrees(math.atan2(-down, horizontal)),
        visible=down <= _AXIS_EPSILON,
    )


def frd_rotation(angles: MountAngles) -> Matrix3:
    """由 Rz(Yaw) Ry(Pitch) Rx(Roll) 生成从局部 FRD 到参考坐标的旋转。"""

    roll = math.radians(angles.roll_deg)
    pitch = math.radians(angles.pitch_deg)
    yaw = math.radians(angles.yaw_deg)
    sr, cr = math.sin(roll), math.cos(roll)
    sp, cp = math.sin(pitch), math.cos(pitch)
    sy, cy = math.sin(yaw), math.cos(yaw)
    return (
        (cy * cp, cy * sp * sr - sy * cr, cy * sp * cr + sy * sr),
        (sy * cp, sy * sp * sr + cy * cr, sy * sp * cr - cy * sr),
        (-sp, cp * sr, cp * cr),
    )


def apply_rotation(matrix: Matrix3, vector: Vector3) -> Vector3:
    return (_dot(matrix[0], vector), _dot(matrix[1], vector), _dot(matrix[2], vector))


def transpose_rotation(matrix: Matrix3) -> Matrix3:
    first, second, third = matrix
    return (
        (first[0], second[0], third[0]),
        (first[1], second[1], third[1]),
        (first[2], second[2], third[2]),
    )


def compose_rotation(outer: Matrix3, inner: Matrix3) -> Matrix3:
    """组合两个旋转，先应用 inner，再应用 outer。"""

    transposed_inner = transpose_rotation(inner)
    return (
        apply_rotation(transposed_inner, outer[0]),
        apply_rotation(transposed_inner, outer[1]),
        apply_rotation(transposed_inner, outer[2]),
    )


def base_to_ned_rotation(deck_to_ned: Matrix3, deck_to_base: Matrix3) -> Matrix3:
    """用同一中心姿态的绝对实测和控制器坐标关系求固定基座旋转。"""

    return compose_rotation(deck_to_ned, transpose_rotation(deck_to_base))


def panel_normal(panel_mount: MountAngles) -> Vector3:
    """返回动台 FRD 中阵面外法线，平装时朝上。"""

    return apply_rotation(frd_rotation(panel_mount), (0.0, 0.0, -1.0))


def beam_direction(direction_deck: Vector3, panel_mount: MountAngles) -> BeamDirection:
    """同时给出动台前向基准和阵面自身轴的方位，离轴角量自外法线。"""

    deck_to_panel = transpose_rotation(frd_rotation(panel_mount))
    x, y, z = apply_rotation(deck_to_panel, _unit(direction_deck))
    planar = math.hypot(x, y)
    intrinsic_azimuth = None
    azimuth = None
    if planar > _AXIS_EPSILON:
        intrinsic_azimuth = _azimuth(x, y)
        # 动台前向在阵面坐标中的投影。点积与二维叉积给出相对此零点的角度。
        forward_x, forward_y, _ = apply_rotation(deck_to_panel, (1.0, 0.0, 0.0))
        if math.hypot(forward_x, forward_y) >= _FORWARD_PROJECTION_MIN:
            azimuth = _azimuth(forward_x * x + forward_y * y, forward_x * y - forward_y * x)
    return BeamDirection(
        azimuth_deg=azimuth,
        off_axis_deg=math.degrees(math.atan2(planar, -z)),
        intrinsic_azimuth_deg=intrinsic_azimuth,
        front_hemisphere=z <= _AXIS_EPSILON,
    )
