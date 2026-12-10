import 'dart:async';

import 'package:argus/app/bootstrap/observer_diagnostics_coordinator.dart';
import 'package:argus/core/client/client.dart';
import 'package:argus/features/startup/startup.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  test('enabling persists before the host starts listening', () async {
    final settings = _FakeObserverDiagnosticsApi();
    final endpoint = _FakeObserverEndpointHostApi();
    final container = _container(
      settings: settings,
      endpoint: endpoint,
      runtimeId: RuntimeInstanceId('a' * 32),
    );
    addTearDown(container.dispose);

    container.read(observerDiagnosticsControllerProvider.notifier);
    await endpoint.preferenceRequest.future;
    expect(endpoint.requests.last.persistedPreference, isFalse);
    expect(
      endpoint.requests.last.runtimeInstanceId,
      RuntimeInstanceId('a' * 32),
    );

    final update = container
        .read(observerDiagnosticsControllerProvider.notifier)
        .setEnabled(true);
    await settings.updateStarted.future;

    expect(endpoint.requests, hasLength(2));
    expect(settings.persisted, isFalse);

    settings.update.complete();
    await update;

    expect(settings.persisted, isTrue);
    expect(endpoint.requests, hasLength(3));
    expect(endpoint.requests.last.persistedPreference, isTrue);
    expect(endpoint.requests.last.runtimeReady, isTrue);
    expect(
      endpoint.requests.last.runtimeInstanceId,
      RuntimeInstanceId('a' * 32),
    );
  });

  test(
    'runtime unavailability forces an unknown preference and closed host',
    () async {
      final settings = _FakeObserverDiagnosticsApi();
      final endpoint = _FakeObserverEndpointHostApi();
      final container = _container(
        settings: settings,
        endpoint: endpoint,
        runtimeId: null,
      );
      addTearDown(container.dispose);

      container.read(observerDiagnosticsControllerProvider.notifier);
      await endpoint.firstRequest.future;

      expect(settings.readCount, 0);
      expect(endpoint.requests.single.persistedPreference, isNull);
      expect(endpoint.requests.single.runtimeReady, isFalse);
      expect(
        container.read(observerDiagnosticsControllerProvider).listenerState,
        'runtime_not_ready',
      );
    },
  );

  test(
    'runtime replacement closes the old endpoint before a settings read returns',
    () async {
      final settings = _FakeObserverDiagnosticsApi()..blockFirstRead = true;
      final endpoint = _FakeObserverEndpointHostApi();
      final container = _container(
        settings: settings,
        endpoint: endpoint,
        runtimeId: RuntimeInstanceId('a' * 32),
      );
      addTearDown(container.dispose);

      container.read(observerDiagnosticsControllerProvider.notifier);
      await settings.readStarted.future;

      container
          .read(_testRuntimeInstanceIdProvider.notifier)
          .set(RuntimeInstanceId('b' * 32));
      settings.currentRuntimeInstanceId = RuntimeInstanceId('b' * 32);
      expect(
        container.read(readyRuntimeInstanceIdProvider),
        RuntimeInstanceId('b' * 32),
      );

      expect(endpoint.requests, hasLength(2));
      expect(endpoint.requests.last.persistedPreference, isNull);
      expect(endpoint.requests.last.runtimeReady, isTrue);
      expect(
        endpoint.requests.last.runtimeInstanceId,
        RuntimeInstanceId('b' * 32),
      );

      settings.firstRead.complete(false);
      await Future<void>.delayed(Duration.zero);
      expect(settings.staleReads, 1);
      expect(
        endpoint.requests
            .where((request) => request.persistedPreference == false)
            .every(
              (request) =>
                  request.runtimeInstanceId == RuntimeInstanceId('b' * 32),
            ),
        isTrue,
      );
    },
  );

  test('runtime replacement invalidates an in-flight settings write', () async {
    final settings = _FakeObserverDiagnosticsApi();
    final endpoint = _FakeObserverEndpointHostApi();
    final container = _container(
      settings: settings,
      endpoint: endpoint,
      runtimeId: RuntimeInstanceId('a' * 32),
    );
    addTearDown(container.dispose);

    final controller = container.read(
      observerDiagnosticsControllerProvider.notifier,
    );
    await endpoint.preferenceRequest.future;
    final beforeReplacement = endpoint.requests.length;
    final update = controller.setEnabled(true);
    await settings.updateStarted.future;

    container
        .read(_testRuntimeInstanceIdProvider.notifier)
        .set(RuntimeInstanceId('b' * 32));
    settings.currentRuntimeInstanceId = RuntimeInstanceId('b' * 32);
    expect(
      container.read(readyRuntimeInstanceIdProvider),
      RuntimeInstanceId('b' * 32),
    );
    expect(endpoint.requests, hasLength(beforeReplacement + 1));
    expect(endpoint.requests.last.persistedPreference, isNull);
    expect(
      endpoint.requests.last.runtimeInstanceId,
      RuntimeInstanceId('b' * 32),
    );

    settings.update.complete();
    await update;
    expect(endpoint.requests, hasLength(beforeReplacement + 1));
    expect(settings.persisted, isFalse);
    expect(settings.staleWrites, 1);
  });
}

final _testRuntimeInstanceIdProvider =
    NotifierProvider<_TestRuntimeInstanceIdNotifier, RuntimeInstanceId?>(
      _TestRuntimeInstanceIdNotifier.new,
    );

final class _TestRuntimeInstanceIdNotifier
    extends Notifier<RuntimeInstanceId?> {
  @override
  RuntimeInstanceId? build() => null;

  void set(RuntimeInstanceId? value) => state = value;
}

ProviderContainer _container({
  required _FakeObserverDiagnosticsApi settings,
  required _FakeObserverEndpointHostApi endpoint,
  required RuntimeInstanceId? runtimeId,
}) {
  final container = ProviderContainer(
    overrides: [
      readyRuntimeInstanceIdProvider.overrideWith(
        (ref) => ref.watch(_testRuntimeInstanceIdProvider),
      ),
      observerDiagnosticsSettingsApiProvider.overrideWithValue(settings),
      observerEndpointHostApiProvider.overrideWithValue(endpoint),
    ],
  );
  settings.currentRuntimeInstanceId = runtimeId;
  container.read(_testRuntimeInstanceIdProvider.notifier).set(runtimeId);
  return container;
}

final class _FakeObserverDiagnosticsApi implements ObserverDiagnosticsApi {
  bool persisted = false;
  RuntimeInstanceId? currentRuntimeInstanceId;
  int readCount = 0;
  int staleReads = 0;
  int staleWrites = 0;
  final Completer<void> updateStarted = Completer<void>();
  final Completer<void> update = Completer<void>();
  final Completer<void> readStarted = Completer<void>();
  final Completer<bool> firstRead = Completer<bool>();
  bool blockFirstRead = false;

  @override
  Future<bool> getEnabled(RuntimeInstanceId expectedRuntimeInstanceId) async {
    readCount++;
    late final bool value;
    if (blockFirstRead && readCount == 1) {
      readStarted.complete();
      value = await firstRead.future;
    } else {
      value = persisted;
    }
    if (expectedRuntimeInstanceId != currentRuntimeInstanceId) {
      staleReads++;
      throw StateError('stale runtime settings read');
    }
    return value;
  }

  @override
  Future<void> setEnabled(
    RuntimeInstanceId expectedRuntimeInstanceId,
    bool enabled,
  ) async {
    if (!updateStarted.isCompleted) updateStarted.complete();
    await update.future;
    if (expectedRuntimeInstanceId != currentRuntimeInstanceId) {
      staleWrites++;
      throw StateError('stale runtime settings write');
    }
    persisted = enabled;
  }
}

final class _FakeObserverEndpointHostApi implements ObserverEndpointHostApi {
  final Completer<void> firstRequest = Completer<void>();
  final Completer<void> preferenceRequest = Completer<void>();
  final List<
    ({
      bool? persistedPreference,
      bool runtimeReady,
      RuntimeInstanceId? runtimeInstanceId,
    })
  >
  requests = [];

  @override
  Future<ObserverEndpointStatus> reconcile({
    required int revision,
    required bool? persistedPreference,
    required bool runtimeReady,
    required RuntimeInstanceId? runtimeInstanceId,
  }) async {
    requests.add((
      persistedPreference: persistedPreference,
      runtimeReady: runtimeReady,
      runtimeInstanceId: runtimeInstanceId,
    ));
    if (!firstRequest.isCompleted) firstRequest.complete();
    if (persistedPreference != null && !preferenceRequest.isCompleted) {
      preferenceRequest.complete();
    }
    return ObserverEndpointStatus(
      persistedPreference: persistedPreference,
      runtimeReady: runtimeReady,
      runtimeInstanceId: runtimeInstanceId,
      listenerState: persistedPreference == true && runtimeReady
          ? 'listening'
          : runtimeReady
          ? 'stopped'
          : 'runtime_not_ready',
      policyAvailable: true,
    );
  }
}
