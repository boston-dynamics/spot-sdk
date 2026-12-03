"""Record a GraphNav map step by step while someone drives Spot (tablet or arm_studio).

Recording needs no lease: it only watches the robot walk. One command per call:

    PYTHONPATH=src python -m utils.graphnav_record $SPOT_IP status
    PYTHONPATH=src python -m utils.graphnav_record $SPOT_IP clear --yes   # wipes the robot's loaded map
    PYTHONPATH=src python -m utils.graphnav_record $SPOT_IP start
    PYTHONPATH=src python -m utils.graphnav_record $SPOT_IP waypoint box  # named waypoint here
    PYTHONPATH=src python -m utils.graphnav_record $SPOT_IP stop
    PYTHONPATH=src python -m utils.graphnav_record $SPOT_IP download recorded_graphs/demo
    PYTHONPATH=src python -m utils.graphnav_record $SPOT_IP optimize      # shortcuts + anchoring

`optimize` works on the map loaded on the robot (no motion); download it afterwards.
`download` writes <dir>/graph, waypoint_snapshots/, edge_snapshots/ (the layout
utils.upload_graph_from_disk and graphnav_viz read).
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from bosdyn.api.graph_nav import recording_pb2
from bosdyn.client.graph_nav import GraphNavClient
from bosdyn.client.recording import GraphNavRecordingServiceClient, NotReadyYetError

from utils import utils

CLIENT = 'arm_studio_recorder'


def _clients(robot):
    return (robot.ensure_client(GraphNavRecordingServiceClient.default_service_name),
            robot.ensure_client(GraphNavClient.default_service_name))


def status(robot) -> dict:
    rec, gn = _clients(robot)
    graph = gn.download_graph()
    loc = gn.get_localization_state().localization
    names = sorted(w.annotations.name for w in graph.waypoints) if graph else []
    seen = sorted(utils.find_any_fiducial(robot, timeout_sec=2.0))
    return {'recording': rec.get_record_status().is_recording,
            'waypoints': len(graph.waypoints) if graph else 0,
            'edges': len(graph.edges) if graph else 0,
            'named': [n for n in names if n and not n.startswith('waypoint_')],
            'localized_to': loc.waypoint_id or None,
            'fiducials_seen': seen}


def start(robot) -> None:
    rec, _ = _clients(robot)
    meta = GraphNavRecordingServiceClient.make_client_metadata(
        session_name='arm_studio demo', client_username='', client_id=CLIENT,
        client_type='Python SDK')
    env = GraphNavRecordingServiceClient.make_recording_environment(
        waypoint_env=GraphNavRecordingServiceClient.make_waypoint_environment(
            client_metadata=meta))
    rec.start_recording(recording_environment=env)


def waypoint(robot, name: str) -> None:
    rec, _ = _clients(robot)
    resp = rec.create_waypoint(waypoint_name=name)
    if resp.status != recording_pb2.CreateWaypointResponse.STATUS_OK:
        raise RuntimeError(f'could not create waypoint {name!r}: status {resp.status}')


def stop(robot) -> None:
    rec, _ = _clients(robot)
    for _ in range(30):
        try:
            rec.stop_recording()
            return
        except NotReadyYetError:
            time.sleep(1.0)        # still processing the last bit of the walk
    raise RuntimeError('recording did not stop within 30 s')


def optimize(robot) -> dict:
    """Close loops (adds shortcut edges between nearby waypoints), then optimize anchoring."""
    from bosdyn.api.graph_nav import map_processing_pb2 as mp
    from bosdyn.client.map_processing import MapProcessingServiceClient
    from google.protobuf.wrappers_pb2 import BoolValue
    client = robot.ensure_client(MapProcessingServiceClient.default_service_name)
    topo = client.process_topology(
        params=mp.ProcessTopologyRequest.Params(
            do_fiducial_loop_closure=BoolValue(value=True),
            do_odometry_loop_closure=BoolValue(value=True)),
        modify_map_on_server=True)
    anch = client.process_anchoring(
        params=mp.ProcessAnchoringRequest.Params(), modify_anchoring_on_server=True,
        stream_intermediate_results=False)
    return {'new_edges': len(topo.new_subgraph.edges),
            'anchoring': mp.ProcessAnchoringResponse.Status.Name(anch.status),
            'iterations': anch.iteration}


def download(robot, out_dir: Path) -> dict:
    _, gn = _clients(robot)
    graph = gn.download_graph()
    if graph is None or not graph.waypoints:
        raise RuntimeError('robot has no graph to download')
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / 'graph').write_bytes(graph.SerializeToString())
    for sub in ('waypoint_snapshots', 'edge_snapshots'):
        (out_dir / sub).mkdir(exist_ok=True)
    for w in graph.waypoints:
        if w.snapshot_id:
            snap = gn.download_waypoint_snapshot(w.snapshot_id)
            (out_dir / 'waypoint_snapshots' / w.snapshot_id).write_bytes(snap.SerializeToString())
    for e in graph.edges:
        if e.snapshot_id:
            snap = gn.download_edge_snapshot(e.snapshot_id)
            (out_dir / 'edge_snapshots' / e.snapshot_id).write_bytes(snap.SerializeToString())
    return {'dir': str(out_dir), 'waypoints': len(graph.waypoints), 'edges': len(graph.edges)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('hostname')
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('status')
    c = sub.add_parser('clear')
    c.add_argument('--yes', action='store_true', help='really wipe the map loaded on the robot')
    sub.add_parser('start')
    w = sub.add_parser('waypoint')
    w.add_argument('name')
    sub.add_parser('stop')
    sub.add_parser('optimize')
    d = sub.add_parser('download')
    d.add_argument('dir', type=Path)
    a = ap.parse_args(argv)

    robot = utils.connect(a.hostname, CLIENT)
    if a.cmd == 'status':
        print(status(robot))
    elif a.cmd == 'clear':
        if not a.yes:
            print('clear wipes the map loaded on the robot; add --yes', file=sys.stderr)
            return 2
        _clients(robot)[1].clear_graph()
        print('robot map cleared')
    elif a.cmd == 'start':
        start(robot)
        print('recording started')
    elif a.cmd == 'waypoint':
        waypoint(robot, a.name)
        print(f'waypoint {a.name!r} created')
    elif a.cmd == 'stop':
        stop(robot)
        print('recording stopped')
    elif a.cmd == 'optimize':
        print(optimize(robot))
    elif a.cmd == 'download':
        print(download(robot, a.dir))
    return 0


if __name__ == '__main__':
    sys.exit(main())
