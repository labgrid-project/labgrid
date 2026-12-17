import asyncio
import os
import signal
import time
from time import monotonic, sleep
from types import SimpleNamespace

import grpc
import pexpect
import pytest
import labgrid.remote.generated.labgrid_coordinator_pb2_grpc as labgrid_coordinator_pb2_grpc
import labgrid.remote.generated.labgrid_coordinator_pb2 as labgrid_coordinator_pb2
from labgrid.remote.common import Place, Reservation, ReservationState
from labgrid.remote.coordinator import Coordinator, CoordinatorError, ExporterError, ResourceImport
from labgrid.util import yaml


class FakeExporterCommandQueue:
    def __init__(self, *, success, reason="release failed", on_command=None):
        self.success = success
        self.reason = reason
        self.on_command = on_command

    def put_nowait(self, command):
        if self.on_command:
            self.on_command(command)
        response = labgrid_coordinator_pb2.ExporterResponse(success=self.success)
        if not self.success:
            response.reason = self.reason
        command.complete(response)


def make_coordinator_with_fake_exporter(
    *,
    release_success,
    release_reason="release failed",
    on_release_command=None,
):
    coordinator = Coordinator.__new__(Coordinator)
    coordinator.lock = asyncio.Lock()
    coordinator.clients = {}
    coordinator.holds = {}
    coordinator.exporters = {
        "peer": SimpleNamespace(
            name="testhost",
            queue=FakeExporterCommandQueue(
                success=release_success,
                reason=release_reason,
                on_command=on_release_command,
            ),
        )
    }
    return coordinator


def make_place_with_acquired_resource():
    place = Place("test")
    place.acquired = "testclient"
    resource = ResourceImport(
        data={
            "cls": "NetworkSerialPort",
            "params": {},
            "acquired": place.name,
            "avail": True,
        },
        path=("testhost", "Testport", "NetworkSerialPort", "NetworkSerialPort"),
    )
    place.acquired_resources.append(resource)
    return place, resource

LIST_PLACE_RESOURCES_PATTERN = "testhost/ClsNotEqualResourceName/NetworkSerialPort/ExampleResource"


@pytest.fixture(scope="function")
def channel_stub():
    import queue

    queue = queue.Queue()

    channel = grpc.insecure_channel("127.0.0.1:20408")
    stub = labgrid_coordinator_pb2_grpc.CoordinatorStub(channel)

    def generate_startup(queue):
        msg = labgrid_coordinator_pb2.ClientInMessage()
        msg.startup.version = "2.0.0"
        msg.startup.name = "testclient"
        messages = [msg]
        for msg in messages:
            yield msg
        while True:
            msg = queue.get()
            yield msg
            queue.task_done()

    stream = stub.ClientStream(generate_startup(queue))
    yield stub
    channel.close()


@pytest.fixture(scope="function")
def coordinator_place(channel_stub):
    name = "test"
    place = labgrid_coordinator_pb2.AddPlaceRequest(name=name)
    res = channel_stub.AddPlace(place)
    assert res, f"There was an error: {res}"
    return channel_stub


@pytest.fixture(scope="function")
def coordinator_reservation(channel_stub):
    res = channel_stub.CreateReservation(
        labgrid_coordinator_pb2.CreateReservationRequest(
            filters={
                "main": labgrid_coordinator_pb2.Reservation.Filter(filter={"board": "test"}),
            },
            prio=1.0,
        )
    )
    assert res, f"There was an error: {res}"
    return res.reservation.token


def test_startup(coordinator):
    pass


def test_coordinator_add_place(coordinator, channel_stub):
    name = "test"
    place = labgrid_coordinator_pb2.AddPlaceRequest(name=name)
    res = channel_stub.AddPlace(place)
    assert res, f"There was an error: {res}"


def test_coordinator_create_place(coordinator, channel_stub):
    name = "test"
    place = labgrid_coordinator_pb2.CreatePlaceRequest(name=name)
    res = channel_stub.CreatePlace(place)
    assert res, f"There was an error: {res}"
    assert res.place.name == name


def test_coordinator_create_place_already_exists(coordinator, channel_stub):
    name = "test"
    place = labgrid_coordinator_pb2.CreatePlaceRequest(name=name)
    res = channel_stub.CreatePlace(place)
    assert res, f"There was an error: {res}"

    with pytest.raises(grpc.RpcError) as excinfo:
        channel_stub.CreatePlace(place)

    assert excinfo.value.code() == grpc.StatusCode.ALREADY_EXISTS
    assert excinfo.value.details() == "Place test already exists"


def test_coordinator_create_place_not_provided(coordinator, channel_stub):
    place = labgrid_coordinator_pb2.CreatePlaceRequest()

    with pytest.raises(grpc.RpcError) as excinfo:
        channel_stub.CreatePlace(place)

    assert excinfo.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert excinfo.value.details() == "name was not a string"


def test_coordinator_del_place(coordinator, channel_stub):
    name = "test"
    place = labgrid_coordinator_pb2.AddPlaceRequest(name=name)
    res = channel_stub.AddPlace(place)
    assert res, f"There was an error: {res}"
    place = labgrid_coordinator_pb2.DeletePlaceRequest(name=name)
    res = channel_stub.DeletePlace(place)
    assert res, f"There was an error: {res}"


def test_coordinator_get_places(coordinator, channel_stub):
    name = "test"
    place = labgrid_coordinator_pb2.AddPlaceRequest(name=name)
    res = channel_stub.AddPlace(place)
    assert res, f"There was an error: {res}"
    name = "test2"
    place = labgrid_coordinator_pb2.AddPlaceRequest(name=name)
    res = channel_stub.AddPlace(place)
    assert res, f"There was an error: {res}"

    request = labgrid_coordinator_pb2.GetPlacesRequest()
    res = channel_stub.GetPlaces(request)

    from labgrid.remote.common import Place

    places = set()
    names = set()
    for pb2 in res.places:
        place = Place.from_pb2(pb2)
        places.add(place)
        names.add(place.name)

    assert len(places) == 2, f"Returned places not two: {places}"
    assert set(names) == {"test", "test2"}, f"There was an error: {res}"


def test_coordinator_exporter_session(coordinator, channel_stub):
    import queue

    queue = queue.Queue()

    def generate_startup(queue):
        msg = labgrid_coordinator_pb2.ExporterInMessage()
        msg.startup.version = "2.0.0"
        msg.startup.name = "testporter"
        messages = [msg]
        for msg in messages:
            yield msg
        while True:
            msg = queue.get()
            yield msg
            queue.task_done()

    coordinator = channel_stub.ExporterStream(generate_startup(queue), wait_for_ready=True)


def test_cleanup_exporter_ignores_request_task_error():
    async def run():
        coordinator = object.__new__(Coordinator)
        removed = []
        coordinator.exporters = {
            "peer": SimpleNamespace(
                groups={"group": {"resource": object()}},
                set_resource=lambda *args: removed.append(args),
            ),
        }

        async def request_task():
            raise RuntimeError("request task failed")

        task = asyncio.create_task(request_task())
        await asyncio.sleep(0)
        await coordinator._cleanup_exporter("peer", task)

        assert "peer" not in coordinator.exporters
        assert removed == [("group", "resource", None)]

    asyncio.run(run())


def test_coordinator_place_acquire(coordinator, coordinator_place):
    stub = coordinator_place
    res = stub.AcquirePlace(labgrid_coordinator_pb2.AcquirePlaceRequest(placename="test"))
    assert res


def test_coordinator_place_acquire_release(coordinator, coordinator_place):
    stub = coordinator_place
    res = stub.AcquirePlace(labgrid_coordinator_pb2.AcquirePlaceRequest(placename="test"))
    assert res
    res = stub.ReleasePlace(labgrid_coordinator_pb2.ReleasePlaceRequest(placename="test"))
    assert res


def test_coordinator_release_resources_removes_resource_on_success():
    coordinator = make_coordinator_with_fake_exporter(release_success=True)
    place, resource = make_place_with_acquired_resource()

    async def release_resources():
        async with coordinator.lock:
            await coordinator._release_resources(place, [resource])

    asyncio.run(release_resources())

    assert resource not in place.acquired_resources


def test_coordinator_release_resources_keeps_resource_on_exporter_failure():
    coordinator = make_coordinator_with_fake_exporter(release_success=False)
    place, resource = make_place_with_acquired_resource()

    async def release_resources():
        async with coordinator.lock:
            await coordinator._release_resources(place, [resource])

    with pytest.raises(ExporterError, match="release failed"):
        asyncio.run(release_resources())

    assert resource in place.acquired_resources


def test_coordinator_place_add_alias(coordinator, coordinator_place):
    stub = coordinator_place
    res = stub.AddPlaceAlias(labgrid_coordinator_pb2.AddPlaceAliasRequest(placename="test", alias="testalias"))
    assert res


def test_coordinator_place_add_remove_alias(coordinator, coordinator_place):
    stub = coordinator_place
    res = stub.AddPlaceAlias(labgrid_coordinator_pb2.AddPlaceAliasRequest(placename="test", alias="testalias"))
    assert res
    res = stub.DeletePlaceAlias(labgrid_coordinator_pb2.DeletePlaceAliasRequest(placename="test", alias="testalias"))
    assert res


def test_coordinator_place_set_tags(coordinator, coordinator_place):
    stub = coordinator_place
    res = stub.SetPlaceTags(labgrid_coordinator_pb2.SetPlaceTagsRequest(placename="test", tags={"one": "two"}))
    assert res


def test_coordinator_place_set_comment(coordinator, coordinator_place):
    stub = coordinator_place
    res = stub.SetPlaceComment(labgrid_coordinator_pb2.SetPlaceCommentRequest(placename="test", comment="testcomment"))
    assert res


def test_coordinator_place_add_match(coordinator, coordinator_place):
    stub = coordinator_place
    res = stub.AddPlaceMatch(
        labgrid_coordinator_pb2.AddPlaceMatchRequest(placename="test", pattern="this/test/pattern")
    )
    assert res


def test_coordinator_place_add_delete_match(coordinator, coordinator_place):
    stub = coordinator_place
    res = stub.AddPlaceMatch(
        labgrid_coordinator_pb2.AddPlaceMatchRequest(placename="test", pattern="this/test/pattern")
    )
    assert res
    res = stub.DeletePlaceMatch(
        labgrid_coordinator_pb2.DeletePlaceMatchRequest(placename="test", pattern="this/test/pattern")
    )
    assert res


def test_coordinator_place_allow(coordinator, coordinator_place):
    stub = coordinator_place
    res = stub.AcquirePlace(labgrid_coordinator_pb2.AcquirePlaceRequest(placename="test"))
    assert res
    res = stub.AllowPlace(labgrid_coordinator_pb2.AllowPlaceRequest(placename="test", user="othertest"))
    assert res
    res = stub.GetPlace(labgrid_coordinator_pb2.GetPlaceRequest(name="test"))
    assert "othertest" in res.place.allowed


def test_coordinator_place_share(coordinator, coordinator_place):
    stub = coordinator_place
    res = stub.AcquirePlace(labgrid_coordinator_pb2.AcquirePlaceRequest(placename="test"))
    assert res
    res = stub.SharePlace(labgrid_coordinator_pb2.SharePlaceRequest(name="test", user="othertest"))
    assert res
    res = stub.GetPlace(labgrid_coordinator_pb2.GetPlaceRequest(name="test"))
    assert "othertest" in res.place.allowed


def test_coordinator_place_share_not_acquired(coordinator, coordinator_place):
    stub = coordinator_place
    with pytest.raises(grpc.RpcError) as excinfo:
        stub.SharePlace(labgrid_coordinator_pb2.SharePlaceRequest(name="test", user="othertest"))

    assert excinfo.value.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert excinfo.value.details() == "Place test is not acquired"


def test_coordinator_place_share_name_not_provided(coordinator, channel_stub):
    request = labgrid_coordinator_pb2.SharePlaceRequest(user="test")

    with pytest.raises(grpc.RpcError) as excinfo:
        channel_stub.SharePlace(request)

    assert excinfo.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert excinfo.value.details() == "name was not a string"


def test_coordinator_place_unshare(coordinator, coordinator_place):
    stub = coordinator_place
    res = stub.AcquirePlace(labgrid_coordinator_pb2.AcquirePlaceRequest(placename="test"))
    assert res
    res = stub.AllowPlace(labgrid_coordinator_pb2.AllowPlaceRequest(placename="test", user="othertest"))
    assert res
    res = stub.UnsharePlace(labgrid_coordinator_pb2.UnsharePlaceRequest(name="test", user="othertest"))
    assert res


def test_coordinator_place_unshare_not_acquired(coordinator, coordinator_place):
    stub = coordinator_place
    with pytest.raises(Exception, match=r".Place test is not acquired.*"):
        stub.UnsharePlace(labgrid_coordinator_pb2.UnsharePlaceRequest(name="test", user="othertest"))


def test_coordinator_place_unshare_not_shared(coordinator, coordinator_place):
    stub = coordinator_place
    res = stub.AcquirePlace(labgrid_coordinator_pb2.AcquirePlaceRequest(placename="test"))
    assert res
    with pytest.raises(Exception, match=r".Place test is not shared with othertest.*"):
        stub.UnsharePlace(labgrid_coordinator_pb2.UnsharePlaceRequest(name="test", user="othertest"))


def test_coordinator_create_reservation(coordinator, coordinator_place):
    tags = {"board": "test"}
    stub = coordinator_place
    res = stub.SetPlaceTags(labgrid_coordinator_pb2.SetPlaceTagsRequest(placename="test", tags=tags))
    assert res
    res = stub.CreateReservation(
        labgrid_coordinator_pb2.CreateReservationRequest(
            filters={
                "main": labgrid_coordinator_pb2.Reservation.Filter(filter={"board": "test"}),
            },
            prio=1.0,
        )
    )
    assert res
    res: labgrid_coordinator_pb2.CreateReservationResponse
    assert len(res.reservation.token) > 0


def test_coordinator_propagate_identity_on_lock_and_release(coordinator, channel_stub, tmpdir):
    with open(tmpdir / "exports.yaml", "w") as f:
        f.write(
            """
        Example:
            NetworkService:
              address: "192.168.0.1"
              username: "root"
        """
        )

    stub = channel_stub

    assert stub.AddPlace(labgrid_coordinator_pb2.AddPlaceRequest(name="place1"))
    assert stub.AddPlaceMatch(
        labgrid_coordinator_pb2.AddPlaceMatchRequest(
            placename="place1", pattern="testexporter/Example/NetworkService"
        )
    )

    with pexpect.spawn("python -m labgrid.remote.exporter --name testexporter exports.yaml", cwd=tmpdir) as spawn:
        spawn.expect("Exporter ready")

        with pexpect.spawn(
            "python -m labgrid.remote.client -p place1 lock",
            cwd=tmpdir,
            env=os.environ | {"LG_HOSTNAME": "somehost", "LG_USERNAME": "someuser"},
        ) as spawn_acquire:
            spawn_acquire.expect("acquired place place1")
            spawn_acquire.expect(pexpect.EOF)

        spawn.expect("INFO:root:Example/NetworkService acquired by somehost/someuser")

        with pexpect.spawn(
            "python -m labgrid.remote.client -p place1 release --kick",
            cwd=tmpdir,
            env=os.environ | {"LG_HOSTNAME": "otherhost", "LG_USERNAME": "otheruser"},
        ) as spawn_release:
            spawn_release.expect("released place place1")
            spawn_release.expect(pexpect.EOF)

        spawn.expect("INFO:root:Example/NetworkService released by otherhost/otheruser")

        spawn.kill(signal.SIGTERM)
        spawn.expect(pexpect.EOF)


@pytest.mark.parametrize(
    "metadata, legacy_name, expected_identity",
    [
        pytest.param(
            (("x-lg-hostname", "releasehost"), ("x-lg-name", "releaser")),
            None,
            "releasehost/releaser",
            id="metadata-without-session",
        ),
        pytest.param(
            (("x-lg-hostname", "releasehost"), ("x-lg-name", "releaser")),
            "legacyhost/legacyuser",
            "releasehost/releaser",
            id="metadata-overrides-session",
        ),
        pytest.param((), "legacyhost/legacyuser", "legacyhost/legacyuser", id="legacy-session"),
    ],
)
@pytest.mark.parametrize("release_success", [True, False], ids=["success", "exporter-failure"])
def test_coordinator_propagate_release_identity(
    mocker, metadata, legacy_name, expected_identity, release_success
):
    place, resource = make_place_with_acquired_resource()
    owner = place.acquired
    requests = []

    def on_release(command):
        requests.append(command.request)
        if release_success:
            resource.data["acquired"] = None

    coordinator = make_coordinator_with_fake_exporter(
        release_success=release_success, on_release_command=on_release
    )
    coordinator.places = {place.name: place}
    coordinator._publish_place = mocker.Mock()
    coordinator._publish_resource = mocker.Mock()
    coordinator.schedule_reservations = mocker.Mock()
    if legacy_name:
        coordinator.clients["client-peer"] = SimpleNamespace(name=legacy_name)
    context = SimpleNamespace(
        invocation_metadata=lambda: metadata,
        peer=lambda: "client-peer",
        abort=mocker.AsyncMock(side_effect=RuntimeError("RPC aborted")),
    )
    request = labgrid_coordinator_pb2.ReleasePlaceRequest(placename=place.name)

    if release_success:
        response = asyncio.run(coordinator.ReleasePlace(request, context))
        assert isinstance(response, labgrid_coordinator_pb2.ReleasePlaceResponse)
        context.abort.assert_not_awaited()
        assert place.acquired is None
        assert not place.acquired_resources
        coordinator.schedule_reservations.assert_called_once_with()
    else:
        with pytest.raises(RuntimeError, match="RPC aborted"):
            asyncio.run(coordinator.ReleasePlace(request, context))
        context.abort.assert_awaited_once_with(
            grpc.StatusCode.FAILED_PRECONDITION,
            f"Failed to release resources for place {place.name}: release failed",
        )
        assert place.acquired == owner
        assert place.acquired_resources == [resource]
        coordinator.schedule_reservations.assert_not_called()
        coordinator._publish_resource.assert_called_once_with(resource)

    assert len(requests) == 1
    assert requests[0].client_identity.id == expected_identity
    assert requests[0].client_identity.id != owner
    assert not requests[0].HasField("place_name")
    coordinator._publish_place.assert_called_once_with(place)


def test_coordinator_cleanup_release_has_empty_identity():
    requests = []
    coordinator = make_coordinator_with_fake_exporter(
        release_success=True, on_release_command=lambda command: requests.append(command.request)
    )
    place, resource = make_place_with_acquired_resource()

    async def release_resources():
        async with coordinator.lock:
            await coordinator._release_resources(place, [resource])

    asyncio.run(release_resources())

    assert len(requests) == 1
    assert requests[0].client_identity.id == ""
    assert not requests[0].HasField("place_name")


@pytest.mark.parametrize("acquired", [None, "original-owner"], ids=["already-free", "different-owner"])
def test_coordinator_release_fromuser_noop_without_identity(mocker, acquired):
    on_release = mocker.Mock()
    coordinator = make_coordinator_with_fake_exporter(
        release_success=True, on_release_command=on_release
    )
    place, resource = make_place_with_acquired_resource()
    place.acquired = acquired
    coordinator.places = {place.name: place}
    context = SimpleNamespace(
        invocation_metadata=lambda: (),
        peer=lambda: "unknown-peer",
        abort=mocker.AsyncMock(side_effect=RuntimeError("RPC aborted")),
    )
    request = labgrid_coordinator_pb2.ReleasePlaceRequest(
        placename=place.name, fromuser="another-owner"
    )

    response = asyncio.run(coordinator.ReleasePlace(request, context))

    assert isinstance(response, labgrid_coordinator_pb2.ReleasePlaceResponse)
    assert place.acquired == acquired
    assert place.acquired_resources == [resource]
    on_release.assert_not_called()
    context.abort.assert_not_awaited()


class ReservationAcquireAbortError(Exception):
    pass


class ReservationAcquireContext:
    def peer(self):
        return "test-peer"

    def invocation_metadata(self):
        return ()

    async def abort(self, code, details):
        raise ReservationAcquireAbortError(details)


def make_coordinator_with_reserved_place():
    coordinator = Coordinator.__new__(Coordinator)
    coordinator.lock = asyncio.Lock()
    coordinator.clients = {"test-peer": SimpleNamespace(name="testuser", queue=asyncio.Queue())}
    coordinator.exporters = {}
    coordinator.places = {}
    coordinator.reservations = {}
    coordinator.holds = {}
    coordinator.save_scheduled = False
    coordinator.reservation_retry_cooldown = 60.0
    coordinator.reservation_place_cooldowns = {}

    reservation = Reservation(
        owner="testuser",
        id="reservation-id",
        state=ReservationState.allocated,
        filters={"main": {"board": "test"}},
        allocations={"main": ["test"]},
        timeout=time.time() + 60,
    )
    place = Place("test", tags={"board": "test"}, reservation=reservation.id)
    coordinator.reservations[reservation.id] = reservation
    coordinator.places[place.name] = place
    return coordinator, reservation, place


def test_acquire_failure_returns_reservation_to_waiting_and_cools_place():
    async def fail_acquire(_place, _resources):
        raise CoordinatorError("acquire failed")

    async def run_test():
        coordinator, reservation, place = make_coordinator_with_reserved_place()
        coordinator._acquire_resources = fail_acquire

        with pytest.raises(ReservationAcquireAbortError, match="Failed to acquire resources"):
            await coordinator.AcquirePlace(
                labgrid_coordinator_pb2.AcquirePlaceRequest(placename=place.name),
                ReservationAcquireContext(),
            )

        assert reservation.state is ReservationState.waiting
        assert reservation.allocations == {}
        assert place.reservation is None
        assert place.acquired is None
        assert place.name in coordinator.reservation_place_cooldowns

        async with coordinator.lock:
            coordinator.schedule_reservations()

        assert reservation.state is ReservationState.waiting
        assert reservation.allocations == {}
        assert place.reservation is None

    asyncio.run(run_test())


def test_coordinator_get_place(coordinator, channel_stub):
    name = "test"
    place = labgrid_coordinator_pb2.AddPlaceRequest(name=name)
    res = channel_stub.AddPlace(place)
    assert res, f"There was an error: {res}"

    request = labgrid_coordinator_pb2.GetPlaceRequest(name=name)
    res = channel_stub.GetPlace(request)

    from labgrid.remote.common import Place

    place = Place.from_pb2(res.place)

    assert place.name == name, f"There was an error: {res}"


def test_coordinator_get_place_missing(coordinator, channel_stub):
    request = labgrid_coordinator_pb2.GetPlaceRequest(name="missing")

    with pytest.raises(grpc.RpcError) as excinfo:
        channel_stub.GetPlace(request)

    assert excinfo.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert excinfo.value.details() == "Place missing does not exist"


def test_coordinator_get_place_not_provided(coordinator, channel_stub):
    request = labgrid_coordinator_pb2.GetPlaceRequest()

    with pytest.raises(grpc.RpcError) as excinfo:
        channel_stub.GetPlace(request)

    assert excinfo.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert excinfo.value.details() == "name was not a string"


def test_coordinator_place_unshare_name_not_provided(coordinator, channel_stub):
    request = labgrid_coordinator_pb2.UnsharePlaceRequest(user="test")

    with pytest.raises(grpc.RpcError) as excinfo:
        channel_stub.UnsharePlace(request)

    assert excinfo.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert excinfo.value.details() == "name was not a string"


def test_coordinator_poll_reservation(coordinator, coordinator_place):
    tags = {"board": "test"}
    stub = coordinator_place
    res = stub.SetPlaceTags(labgrid_coordinator_pb2.SetPlaceTagsRequest(placename="test", tags=tags))
    assert res
    res = stub.CreateReservation(
        labgrid_coordinator_pb2.CreateReservationRequest(
            filters={
                "main": labgrid_coordinator_pb2.Reservation.Filter(filter=tags),
            },
            prio=1.0,
        )
    )
    assert res
    token = res.reservation.token
    res = stub.PollReservation(labgrid_coordinator_pb2.PollReservationRequest(token=token))
    assert res
    assert res.reservation.token == token


def test_coordinator_poll_reservation_not_found(coordinator, coordinator_place):
    stub = coordinator_place
    with pytest.raises(grpc.RpcError) as excinfo:
        stub.PollReservation(labgrid_coordinator_pb2.PollReservationRequest(token="nonexistent"))

    assert excinfo.value.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert excinfo.value.details() == "Reservation nonexistent does not exist"


def test_coordinator_refresh_reservation(coordinator, coordinator_place):
    tags = {"board": "test"}
    stub = coordinator_place
    res = stub.SetPlaceTags(labgrid_coordinator_pb2.SetPlaceTagsRequest(placename="test", tags=tags))
    assert res
    res = stub.CreateReservation(
        labgrid_coordinator_pb2.CreateReservationRequest(
            filters={
                "main": labgrid_coordinator_pb2.Reservation.Filter(filter=tags),
            },
            prio=1.0,
        )
    )
    assert res
    token = res.reservation.token
    res = stub.RefreshReservation(labgrid_coordinator_pb2.RefreshReservationRequest(reservation_id=token))
    assert res
    assert res.reservation.token == token


def test_coordinator_refresh_reservation_not_found(coordinator, coordinator_place):
    stub = coordinator_place
    with pytest.raises(grpc.RpcError) as excinfo:
        stub.RefreshReservation(labgrid_coordinator_pb2.RefreshReservationRequest(reservation_id="nonexistent"))

    assert excinfo.value.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert excinfo.value.details() == "Reservation nonexistent does not exist"


def wait_for_list_place_resources(stub, name, expected_count, timeout=5.0):
    deadline = monotonic() + timeout
    request = labgrid_coordinator_pb2.ListPlaceResourcesRequest(name=name)
    while monotonic() < deadline:
        res = stub.ListPlaceResources(request)
        if len(res.resources) == expected_count:
            return res
        sleep(0.1)
    return stub.ListPlaceResources(request)


def wait_for_list_resources(stub, expected_count, timeout=5.0):
    deadline = monotonic() + timeout
    request = labgrid_coordinator_pb2.ListResourcesRequest()
    while monotonic() < deadline:
        res = stub.ListResources(request)
        if len(res.resources) == expected_count:
            return res
        sleep(0.1)
    return stub.ListResources(request)


def test_coordinator_list_place_resources(coordinator, coordinator_place, exporter):
    stub = coordinator_place
    res = stub.AddPlaceMatch(
        labgrid_coordinator_pb2.AddPlaceMatchRequest(placename="test", pattern=LIST_PLACE_RESOURCES_PATTERN)
    )
    assert res
    res = wait_for_list_place_resources(stub, "test", 1)
    assert len(res.resources) == 1
    assert res.resources[0].cls == "NetworkSerialPort"
    assert res.resources[0].path.exporter_name == "testhost"
    assert res.resources[0].path.group_name == "ClsNotEqualResourceName"
    assert res.resources[0].path.resource_name == "ExampleResource"


def test_coordinator_list_place_resources_no_matches(coordinator, coordinator_place, exporter):
    stub = coordinator_place
    res = stub.AddPlaceMatch(
        labgrid_coordinator_pb2.AddPlaceMatchRequest(placename="test", pattern=LIST_PLACE_RESOURCES_PATTERN)
    )
    assert res
    res = wait_for_list_place_resources(stub, "test", 1)
    assert len(res.resources) == 1
    res = stub.DeletePlaceMatch(
        labgrid_coordinator_pb2.DeletePlaceMatchRequest(placename="test", pattern=LIST_PLACE_RESOURCES_PATTERN)
    )
    assert res
    res = stub.ListPlaceResources(labgrid_coordinator_pb2.ListPlaceResourcesRequest(name="test"))
    assert res
    assert len(res.resources) == 0


def test_coordinator_list_place_resources_place_does_not_exist(coordinator, coordinator_place):
    stub = coordinator_place
    with pytest.raises(grpc.RpcError) as excinfo:
        stub.ListPlaceResources(labgrid_coordinator_pb2.ListPlaceResourcesRequest(name="test_nonexistant_place"))

    assert excinfo.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert excinfo.value.details() == "Place test_nonexistant_place does not exist"


def test_coordinator_list_place_resources_name_not_provided(coordinator, coordinator_place):
    stub = coordinator_place
    with pytest.raises(grpc.RpcError) as excinfo:
        stub.ListPlaceResources(labgrid_coordinator_pb2.ListPlaceResourcesRequest())

    assert excinfo.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert excinfo.value.details() == "name was not a string"


def test_coordinator_list_resources(coordinator, coordinator_place, exporter):
    stub = coordinator_place
    res = wait_for_list_resources(stub, 5)
    assert len(res.resources) == 5


def test_coordinator_list_places(coordinator, coordinator_place):
    stub = coordinator_place
    res = stub.ListPlaces(labgrid_coordinator_pb2.ListPlacesRequest())
    assert res
    assert len(res.places) == 1
    assert res.places[0].name == "test"


def test_coordinator_list_reservations(coordinator, coordinator_place, coordinator_reservation):
    stub = coordinator_place
    res = stub.ListReservations(labgrid_coordinator_pb2.ListReservationsRequest())
    assert res
    assert len(res.reservations) == 1
    assert res.reservations[0].token == coordinator_reservation

def test_coordinator_place_set_remote_place_config(coordinator, coordinator_place):
    stub = coordinator_place
    changed = stub.GetPlace(labgrid_coordinator_pb2.GetPlaceRequest(name="test")).place.changed
    res = stub.SetPlaceRemotePlaceConfig(
        labgrid_coordinator_pb2.SetPlaceRemotePlaceConfigRequest(
            placename="test", changed=changed, remote_place_config="drivers: {SerialDriver: {}}"
        )
    )
    assert res

    # the empty string removes the remote place config, the request needs the new change time
    changed = stub.GetPlace(labgrid_coordinator_pb2.GetPlaceRequest(name="test")).place.changed
    res = stub.SetPlaceRemotePlaceConfig(
        labgrid_coordinator_pb2.SetPlaceRemotePlaceConfigRequest(placename="test", changed=changed, remote_place_config="")
    )
    assert res


def test_coordinator_place_set_remote_place_config_changed(coordinator, coordinator_place):
    stub = coordinator_place
    changed = stub.GetPlace(labgrid_coordinator_pb2.GetPlaceRequest(name="test")).place.changed
    request = labgrid_coordinator_pb2.SetPlaceRemotePlaceConfigRequest(
        placename="test", changed=changed, remote_place_config="drivers: {SerialDriver: {}}"
    )
    assert stub.SetPlaceRemotePlaceConfig(request)

    # the place changed, so the same request must be rejected now
    with pytest.raises(grpc.RpcError) as excinfo:
        stub.SetPlaceRemotePlaceConfig(request)
    assert excinfo.value.code() == grpc.StatusCode.FAILED_PRECONDITION


def test_coordinator_save_on_shutdown(coordinator, coordinator_place):
    # stop the coordinator which just got a place via the coordinator_place fixture so it can't
    # save within the 15 second save interval
    coordinator.stop()
    # start again
    coordinator.start()

    # make sure the place survived the restart
    stub = coordinator_place
    res = stub.GetPlace(labgrid_coordinator_pb2.GetPlaceRequest(name="test"))
    assert res.place.name == "test"


class ClientConnection:
    """A client connection with an open ClientStream, like labgrid-client's."""

    def __init__(self, name="testclient"):
        import queue

        self.queue = queue.Queue()
        self.channel = grpc.insecure_channel("127.0.0.1:20408")
        self.stub = labgrid_coordinator_pb2_grpc.CoordinatorStub(self.channel)

        def messages():
            msg = labgrid_coordinator_pb2.ClientInMessage()
            msg.startup.version = "2.0.0"
            msg.startup.name = name
            yield msg
            msg = labgrid_coordinator_pb2.ClientInMessage()
            msg.sync.id = 1
            yield msg
            while (msg := self.queue.get()) is not None:
                yield msg

        self.stream = self.stub.ClientStream(messages())
        # the coordinator answers the sync after it has processed the startup
        for out_msg in self.stream:
            if out_msg.HasField("sync"):
                break

    def close(self):
        self.queue.put(None)
        self.channel.close()


def restart_coordinator(coordinator, args=None):
    coordinator.stop()
    if args is not None:
        coordinator.args = args
    coordinator.start()


def get_place(stub, name="test"):
    return stub.GetPlace(labgrid_coordinator_pb2.GetPlaceRequest(name=name)).place


@pytest.mark.parametrize("restore_acquired", [False, True], ids=["default", "restore-acquired"])
def test_coordinator_restart_acquired_place(coordinator, restore_acquired):
    client = ClientConnection()
    client.stub.CreatePlace(labgrid_coordinator_pb2.CreatePlaceRequest(name="test"))
    client.stub.AcquirePlace(labgrid_coordinator_pb2.AcquirePlaceRequest(placename="test"))
    client.stub.SharePlace(labgrid_coordinator_pb2.SharePlaceRequest(name="test", user="otherhost/otheruser"))
    client.close()

    restart_coordinator(coordinator, "--restore-acquired" if restore_acquired else "")

    client = ClientConnection()
    try:
        place = get_place(client.stub)
        if restore_acquired:
            assert place.acquired == "testclient"
            assert list(place.allowed) == ["otherhost/otheruser"]
            client.stub.ReleasePlace(labgrid_coordinator_pb2.ReleasePlaceRequest(placename="test"))
            assert not get_place(client.stub).acquired
        else:
            assert not place.acquired
            assert not place.allowed
    finally:
        client.close()


def test_coordinator_restore_acquired_resources(tmpdir):
    path = ("testhost", "Testport", "NetworkSerialPort", "NetworkSerialPort")
    place = Place("test", acquired="testhost/testuser", reservation="dangling")
    place.acquired_resources.append(path)
    place.allowed.add("otherhost/otheruser")
    tmpdir.join("places.yaml").write(yaml.dump({"test": place.asdict()}))

    for restore_acquired in (False, True):
        coordinator = Coordinator.__new__(Coordinator)
        coordinator.restore_acquired = restore_acquired
        with tmpdir.as_cwd():
            coordinator.load()
        restored = coordinator.places["test"]
        assert restored.reservation is None
        if not restore_acquired:
            assert restored.acquired is None
            assert restored.acquired_resources == []
            assert restored.allowed == set()
            continue
        assert restored.acquired == "testhost/testuser"
        assert restored.allowed == {"otherhost/otheruser"}
        (resource,) = restored.acquired_resources
        # the exporter is not connected yet, so the resource is orphaned until
        # _synchronize_resources() acquires it again
        assert resource.path == path
        assert resource.orphaned
        assert resource.acquired == "test"
        assert restored.as_pb2().acquired_resources == ["/".join(path)]


def acquire_held(stub, name="test", **kwargs):
    request = labgrid_coordinator_pb2.AcquirePlaceRequest(placename=name, release_on_disconnect=True, **kwargs)
    return stub.AcquirePlace(request).hold_token


def wait_for_release(stub, name="test", timeout=10.0):
    deadline = monotonic() + timeout
    while get_place(stub, name).acquired:
        assert monotonic() < deadline, f"place {name} was not released"
        sleep(0.1)


@pytest.fixture
def hold_coordinator(coordinator):
    restart_coordinator(coordinator, "--hold-grace 1")
    return coordinator


def test_coordinator_hold_released_on_disconnect(hold_coordinator):
    client = ClientConnection()
    client.stub.CreatePlace(labgrid_coordinator_pb2.CreatePlaceRequest(name="test"))
    assert acquire_held(client.stub)
    client.close()

    other = ClientConnection("otherclient")
    try:
        wait_for_release(other.stub)
    finally:
        other.close()


def test_coordinator_plain_acquire_survives_disconnect(hold_coordinator):
    client = ClientConnection()
    client.stub.CreatePlace(labgrid_coordinator_pb2.CreatePlaceRequest(name="test"))
    res = client.stub.AcquirePlace(labgrid_coordinator_pb2.AcquirePlaceRequest(placename="test"))
    assert not res.hold_token
    client.close()

    other = ClientConnection("otherclient")
    try:
        sleep(2)
        assert get_place(other.stub).acquired == "testclient"
    finally:
        other.close()


def test_coordinator_hold_resumed(hold_coordinator):
    client = ClientConnection()
    client.stub.CreatePlace(labgrid_coordinator_pb2.CreatePlaceRequest(name="test"))
    token = acquire_held(client.stub)
    client.close()

    client = ClientConnection()
    try:
        assert acquire_held(client.stub, hold_token=token) == token
        sleep(2)
        assert get_place(client.stub).acquired == "testclient"
        client.stub.ReleasePlace(labgrid_coordinator_pb2.ReleasePlaceRequest(placename="test"))
    finally:
        client.close()


def test_coordinator_hold_resume_refused(hold_coordinator):
    client = ClientConnection()
    client.stub.CreatePlace(labgrid_coordinator_pb2.CreatePlaceRequest(name="test"))
    token = acquire_held(client.stub)
    client.close()

    # another user cannot take over the hold, even with its token
    other = ClientConnection("otherclient")
    try:
        with pytest.raises(grpc.RpcError) as excinfo:
            acquire_held(other.stub, hold_token=token)
        assert excinfo.value.code() == grpc.StatusCode.FAILED_PRECONDITION
    finally:
        other.close()

    client = ClientConnection()
    try:
        with pytest.raises(grpc.RpcError) as excinfo:
            acquire_held(client.stub, hold_token="wrong")
        assert excinfo.value.code() == grpc.StatusCode.FAILED_PRECONDITION

        # once released, the hold cannot be resumed
        wait_for_release(client.stub)
        with pytest.raises(grpc.RpcError) as excinfo:
            acquire_held(client.stub, hold_token=token)
        assert excinfo.value.code() == grpc.StatusCode.FAILED_PRECONDITION
    finally:
        client.close()


def test_coordinator_hold_needs_client_stream(hold_coordinator):
    client = ClientConnection()
    client.stub.CreatePlace(labgrid_coordinator_pb2.CreatePlaceRequest(name="test"))
    client.close()

    channel = grpc.insecure_channel("127.0.0.1:20408")
    try:
        stub = labgrid_coordinator_pb2_grpc.CoordinatorStub(channel)
        with pytest.raises(grpc.RpcError) as excinfo:
            stub.AcquirePlace(
                labgrid_coordinator_pb2.AcquirePlaceRequest(placename="test", release_on_disconnect=True),
                metadata=(("x-lg-hostname", "testhost"), ("x-lg-name", "testuser")),
            )
        assert excinfo.value.code() == grpc.StatusCode.FAILED_PRECONDITION
        assert not get_place(stub).acquired
    finally:
        channel.close()


def test_coordinator_hold_reacquired_by_plain_acquire(hold_coordinator):
    """A hold released and acquired again without --hold must not be released by
    the disconnect of the first holder."""
    client = ClientConnection()
    client.stub.CreatePlace(labgrid_coordinator_pb2.CreatePlaceRequest(name="test"))
    acquire_held(client.stub)
    client.stub.ReleasePlace(labgrid_coordinator_pb2.ReleasePlaceRequest(placename="test"))
    client.stub.AcquirePlace(labgrid_coordinator_pb2.AcquirePlaceRequest(placename="test"))
    client.close()

    other = ClientConnection("otherclient")
    try:
        sleep(2)
        assert get_place(other.stub).acquired == "testclient"
    finally:
        other.close()


@pytest.mark.parametrize("resume", [False, True], ids=["not-resumed", "resumed"])
def test_coordinator_hold_across_restart(coordinator, resume):
    restart_coordinator(coordinator, "--restore-acquired --hold-grace 3")
    client = ClientConnection()
    client.stub.CreatePlace(labgrid_coordinator_pb2.CreatePlaceRequest(name="test"))
    token = acquire_held(client.stub)
    client.close()

    restart_coordinator(coordinator)

    client = ClientConnection()
    try:
        assert get_place(client.stub).acquired == "testclient"
        if resume:
            assert acquire_held(client.stub, hold_token=token) == token
            sleep(4)
            assert get_place(client.stub).acquired == "testclient"
        else:
            wait_for_release(client.stub)
    finally:
        client.close()
