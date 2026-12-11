import 'dart:async';

import 'package:argus/core/client/client.dart';
import 'package:argus/features/startup/startup.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import 'client_bootstrap.dart';

/// Sanitized state reported by the application-owned Android socket endpoint.
final class ObserverEndpointStatus {
  const ObserverEndpointStatus({
    required this.persistedPreference,
    required this.runtimeReady,
    required this.runtimeInstanceId,
    required this.listenerState,
    required this.policyAvailable,
  });

  final bool? persistedPreference;
  final bool runtimeReady;
  final RuntimeInstanceId? runtimeInstanceId;
  final String listenerState;
  final bool policyAvailable;
}

/// Host control for reconciling the persisted setting with one runtime generation.
abstract interface class ObserverEndpointHostApi {
  Future<ObserverEndpointStatus> reconcile({
    required int revision,
    required bool? persistedPreference,
    required bool runtimeReady,
    required RuntimeInstanceId? runtimeInstanceId,
  });
}

final observerEndpointHostApiProvider = Provider<ObserverEndpointHostApi>(
  (ref) => const _MethodChannelObserverEndpointHostApi(),
);

final observerDiagnosticsSettingsApiProvider =
    Provider<ObserverDiagnosticsApi?>(
      (ref) => ref.watch(argusClientProvider).observerDiagnostics,
    );

final observerDiagnosticsControllerProvider =
    NotifierProvider<ObserverDiagnosticsController, ObserverDiagnosticsState>(
      ObserverDiagnosticsController.new,
    );

/// Current preference, runtime readiness, and endpoint state remain separate.
final class ObserverDiagnosticsState {
  const ObserverDiagnosticsState({
    required this.persistedPreference,
    required this.runtimeReady,
    required this.listenerState,
    required this.policyAvailable,
    required this.saving,
    required this.errorMessage,
  });

  const ObserverDiagnosticsState.initial()
    : persistedPreference = null,
      runtimeReady = false,
      listenerState = 'runtime_not_ready',
      policyAvailable = false,
      saving = false,
      errorMessage = null;

  final bool? persistedPreference;
  final bool runtimeReady;
  final String listenerState;
  final bool policyAvailable;
  final bool saving;
  final String? errorMessage;
}

/// Keeps the endpoint aligned with committed settings and runtime generations.
class ObserverDiagnosticsController extends Notifier<ObserverDiagnosticsState> {
  Future<void> _queue = Future<void>.value();
  int _revision = 0;
  int _generation = 0;

  @override
  ObserverDiagnosticsState build() {
    ref.listen<RuntimeInstanceId?>(readyRuntimeInstanceIdProvider, (_, next) {
      final generation = ++_generation;
      unawaited(
        _apply(
          runtimeReady: next != null,
          runtimeInstanceId: next,
          preference: null,
          generation: generation,
        ),
      );
      if (next != null) {
        unawaited(_enqueue(() => _loadAndApply(next, generation: generation)));
      }
    });
    ref.onDispose(() => _generation++);
    final runtimeId = ref.read(readyRuntimeInstanceIdProvider);
    final generation = ++_generation;
    unawaited(
      _apply(
        runtimeReady: runtimeId != null,
        runtimeInstanceId: runtimeId,
        preference: null,
        generation: generation,
      ),
    );
    unawaited(_enqueue(() => _loadAndApply(runtimeId, generation: generation)));
    return const ObserverDiagnosticsState.initial();
  }

  Future<void> setEnabled(bool enabled) {
    final generation = _generation;
    return _enqueue(() async {
      if (generation != _generation) return;
      final runtimeId = ref.read(readyRuntimeInstanceIdProvider);
      if (runtimeId == null) {
        state = ObserverDiagnosticsState(
          persistedPreference: state.persistedPreference,
          runtimeReady: false,
          listenerState: 'runtime_not_ready',
          policyAvailable: state.policyAvailable,
          saving: false,
          errorMessage: 'The application runtime is not ready.',
        );
        return;
      }
      if (runtimeId != ref.read(readyRuntimeInstanceIdProvider)) return;

      final settings = ref.read(observerDiagnosticsSettingsApiProvider);
      if (settings == null) {
        state = ObserverDiagnosticsState(
          persistedPreference: null,
          runtimeReady: true,
          listenerState: 'preference_unavailable',
          policyAvailable: state.policyAvailable,
          saving: false,
          errorMessage: 'Observer diagnostics settings are unavailable.',
        );
        await _apply(
          runtimeReady: true,
          runtimeInstanceId: runtimeId,
          preference: null,
          generation: generation,
        );
        return;
      }

      state = ObserverDiagnosticsState(
        persistedPreference: state.persistedPreference,
        runtimeReady: true,
        listenerState: state.listenerState,
        policyAvailable: state.policyAvailable,
        saving: true,
        errorMessage: null,
      );
      try {
        await settings.setEnabled(runtimeId, enabled);
      } catch (_) {
        if (generation != _generation ||
            runtimeId != ref.read(readyRuntimeInstanceIdProvider)) {
          return;
        }
        state = ObserverDiagnosticsState(
          persistedPreference: state.persistedPreference,
          runtimeReady: true,
          listenerState: state.listenerState,
          policyAvailable: state.policyAvailable,
          saving: false,
          errorMessage: 'The observer diagnostics setting could not be saved.',
        );
        return;
      }
      if (generation != _generation ||
          runtimeId != ref.read(readyRuntimeInstanceIdProvider)) {
        return;
      }
      state = ObserverDiagnosticsState(
        persistedPreference: enabled,
        runtimeReady: true,
        listenerState: state.listenerState,
        policyAvailable: state.policyAvailable,
        saving: false,
        errorMessage: null,
      );
      await _apply(
        runtimeReady: true,
        runtimeInstanceId: runtimeId,
        preference: enabled,
        generation: generation,
      );
    });
  }

  Future<void> _loadAndApply(
    RuntimeInstanceId? runtimeId, {
    required int generation,
  }) async {
    if (generation != _generation ||
        runtimeId != ref.read(readyRuntimeInstanceIdProvider)) {
      return;
    }
    if (runtimeId == null) {
      return;
    }

    bool? preference;
    String? failureMessage;
    try {
      preference = await ref
          .read(observerDiagnosticsSettingsApiProvider)
          ?.getEnabled(runtimeId);
      if (preference == null) {
        failureMessage = 'Observer diagnostics settings are unavailable.';
      }
    } catch (_) {
      failureMessage = 'Observer diagnostics settings could not be read.';
    }
    if (generation != _generation ||
        runtimeId != ref.read(readyRuntimeInstanceIdProvider)) {
      return;
    }
    await _apply(
      runtimeReady: true,
      runtimeInstanceId: runtimeId,
      preference: preference,
      generation: generation,
      errorMessage: failureMessage,
    );
  }

  Future<void> _apply({
    required bool runtimeReady,
    required RuntimeInstanceId? runtimeInstanceId,
    required bool? preference,
    int? generation,
    String? errorMessage,
  }) async {
    final currentGeneration = generation ?? _generation;
    if (currentGeneration != _generation ||
        runtimeInstanceId != ref.read(readyRuntimeInstanceIdProvider)) {
      return;
    }
    try {
      final status = await ref
          .read(observerEndpointHostApiProvider)
          .reconcile(
            revision: ++_revision,
            persistedPreference: preference,
            runtimeReady: runtimeReady,
            runtimeInstanceId: runtimeInstanceId,
          );
      if (currentGeneration != _generation) return;
      if (status.runtimeReady != runtimeReady ||
          status.runtimeInstanceId != runtimeInstanceId) {
        throw StateError('Endpoint reported a different runtime generation.');
      }
      state = ObserverDiagnosticsState(
        persistedPreference: preference,
        runtimeReady: runtimeReady,
        listenerState: status.listenerState,
        policyAvailable: status.policyAvailable,
        saving: false,
        errorMessage: errorMessage,
      );
    } catch (_) {
      if (currentGeneration != _generation) return;
      state = ObserverDiagnosticsState(
        persistedPreference: preference,
        runtimeReady: runtimeReady,
        listenerState: 'unavailable',
        policyAvailable: false,
        saving: false,
        errorMessage:
            errorMessage ?? 'The local observer endpoint is unavailable.',
      );
    }
  }

  Future<void> _enqueue(Future<void> Function() action) {
    final next = _queue.then((_) => action());
    _queue = next.catchError((Object _) {});
    return next;
  }
}

final class _MethodChannelObserverEndpointHostApi
    implements ObserverEndpointHostApi {
  const _MethodChannelObserverEndpointHostApi();

  static const _channel = MethodChannel(
    'com.argusromtoolkit.argus/observer-v1',
  );

  @override
  Future<ObserverEndpointStatus> reconcile({
    required int revision,
    required bool? persistedPreference,
    required bool runtimeReady,
    required RuntimeInstanceId? runtimeInstanceId,
  }) async {
    final response = await _channel
        .invokeMapMethod<Object?, Object?>('reconcile', <String, Object?>{
          'revision': revision,
          'persistedPreference': persistedPreference,
          'runtimeReady': runtimeReady,
          'runtimeInstanceId': runtimeInstanceId?.value,
        });
    if (response == null) throw StateError('Endpoint returned no state.');
    final preference = response['persistedPreference'];
    final ready = response['runtimeReady'];
    final runtimeValue = response['runtimeInstanceId'];
    final listener = response['listenerState'];
    final policyAvailable = response['policyAvailable'];
    final runtime = runtimeValue is String
        ? RuntimeInstanceId(runtimeValue)
        : null;
    if ((preference != null && preference is! bool) ||
        ready is! bool ||
        (runtimeValue != null && (runtime == null || !runtime.isValid)) ||
        (ready != (runtime != null)) ||
        (runtimeReady != (runtime != null)) ||
        listener is! String ||
        policyAvailable is! bool) {
      throw StateError('Endpoint returned an invalid state.');
    }
    return ObserverEndpointStatus(
      persistedPreference: preference as bool?,
      runtimeReady: ready,
      runtimeInstanceId: runtime,
      listenerState: listener,
      policyAvailable: policyAvailable,
    );
  }
}
