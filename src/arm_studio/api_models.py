"""Request bodies for the arm_studio API."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field


class TakeReq(BaseModel):
    own_estop: bool = False
    force: bool = False


class ConstraintIn(BaseModel):
    mode: Literal['top_down', 'sideways']
    angle_deg: Optional[float] = None   # sideways None = heading from shoulder to target


class MoveReq(BaseModel):
    target: list[float] = Field(min_length=3, max_length=3)
    constraint: ConstraintIn
    clearance_m: float = Field(0.10, ge=0.0, le=0.5)
    object_offset_m: float = Field(0.05, ge=0.0, le=0.3)


class ContactReq(BaseModel):
    max_travel_m: float = Field(0.15, gt=0.0, le=0.25)
    contact_n: float = Field(8.0, gt=0.0)


class JogReq(BaseModel):
    dx: float = 0.0
    dy: float = 0.0
    dz: float = 0.0
    dangle_deg: float = 0.0


class GripperReq(BaseModel):
    open: bool


class StandReq(BaseModel):
    height: float = Field(0.0, ge=-0.2, le=0.2)   # lower than -0.2 reads as sitting


class WalkReq(BaseModel):
    x: float          # goal in odom (m)
    y: float
    yaw: float        # goal heading in odom (rad)


GraspMode = Optional[Literal['top_down', 'sideways']]   # None: let Spot choose


class PickPixelReq(BaseModel):
    camera: Literal['hand', 'frontleft', 'frontright']
    u: float
    v: float
    mode: GraspMode = None


class PickBoxReq(BaseModel):
    center: list[float] = Field(min_length=3, max_length=3)   # odom
    size: list[float] = Field(min_length=3, max_length=3)     # forward, left, up extent (m)
    mode: GraspMode = None


class PixelReq(BaseModel):
    u: float
    v: float


class CaptureReq(BaseModel):
    name: str = Field(min_length=1)
    clearance_m: float = 0.10
    object_offset_m: float = 0.05
    contact_n: float = 8.0
    action: Literal['place', 'pose'] = 'place'
    notes: str = ''
    overwrite: bool = False
