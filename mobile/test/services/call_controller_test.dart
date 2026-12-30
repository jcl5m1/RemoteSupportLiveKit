// The choice of the person about the microphone and the camera, with a fake room.
import 'dart:async';
import 'dart:collection';
import 'package:flutter_test/flutter_test.dart';
import 'package:livekit_client/livekit_client.dart';
import 'package:remote_support/models/call_state.dart';
import 'package:remote_support/services/api_client.dart';
import 'package:remote_support/services/call_controller.dart';

class FakeLocal implements LocalParticipant {
  bool allowed = false, mic = false, cam = false;
  bool cameraMissing = false;
  Completer<void>? hold; // the start waits here; without the permission it fails
  @override
  ParticipantPermissions get permissions => ParticipantPermissions(canPublish: allowed);
  @override
  bool isMicrophoneEnabled() => mic;
  @override
  bool isCameraEnabled() => cam;
  @override
  Future<LocalTrackPublication?> setMicrophoneEnabled(bool on, {AudioCaptureOptions? audioCaptureOptions}) async {
    if (on && hold != null) {
      await hold!.future;
      if (!allowed) throw TrackPublishException();
    }
    mic = on;
    return null;
  }
  @override
  Future<LocalTrackPublication?> setCameraEnabled(bool on, {CameraCaptureOptions? cameraCaptureOptions}) async {
    if (on && cameraMissing) throw TrackCreateException('no camera');
    cam = on;
    return null;
  }
  @override
  dynamic noSuchMethod(Invocation i) => i.memberName == #trackPublications ? <String, LocalTrackPublication>{} : super.noSuchMethod(i);
}

class FakeRoom implements Room {
  final local = FakeLocal();
  @override
  final EventsEmitter<RoomEvent> events = EventsEmitter<RoomEvent>();
  @override
  LocalParticipant? get localParticipant => local;
  @override
  dynamic noSuchMethod(Invocation i) {
    if (i.memberName == #connect || i.memberName == #dispose || i.memberName == #disconnect) return Future<bool>.value(true);
    if (i.memberName == #remoteParticipants) return UnmodifiableMapView<String, RemoteParticipant>({});
    return super.noSuchMethod(i);
  }
  void permit(bool yes) {
    final old = local.permissions;
    local.allowed = yes;
    // ignore: invalid_use_of_internal_member
    events.emit(ParticipantPermissionsUpdatedEvent(participant: local, permissions: local.permissions, oldPermissions: old));
  }
}

Future<void> settle() => Future.delayed(const Duration(milliseconds: 20));

Future<(CallController, FakeRoom)> join() async {
  final room = FakeRoom();
  final controller = CallController(ApiClient('http://x'), newRoom: (_) => room);
  addTearDown(controller.dispose);
  await controller.connect(wsUrl: 'ws://x', token: 't', role: Role.support, sessionId: 's');
  return (controller, room);
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  for (final lost in [false, true]) {
    test('the microphone is on after the second notice, lost while it started: $lost', () async {
      final (controller, room) = await join();
      final hold = Completer<void>();
      if (lost) room.local.hold = hold;
      room.permit(true);
      await settle();
      room.permit(false);
      await settle();
      hold.complete();
      room.local.hold = null;
      await settle();
      room.permit(true);
      await settle();
      expect((controller.microphoneOn, room.local.mic), (true, true));
      expect((controller.cameraOn, room.local.cam), (true, true));
    });
  }

  test('a tap on "Mute" while the devices start counts, also without a camera', () async {
    final (controller, room) = await join();
    final hold = Completer<void>();
    room.local
      ..hold = hold
      ..cameraMissing = true;
    room.permit(true);
    await settle();
    unawaited(controller.toggleMicrophone());
    hold.complete();
    await settle();
    expect((controller.microphoneOn, room.local.mic), (false, false));
    expect(controller.cameraOn, isFalse); // the button shows that it is off
  });
}
