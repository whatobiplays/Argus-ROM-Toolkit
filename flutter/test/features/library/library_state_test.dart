import 'package:argus/core/client/client.dart';
import 'package:argus/features/library/application/library_state.dart';
import 'package:flutter_test/flutter_test.dart';

import 'library_test_fakes.dart';

void main() {
  test(
    'Library scope identity uses the variant and exact opaque identifier',
    () {
      final platform = LibraryScope.platform('shared-ID');
      final source = LibraryScope.source('shared-ID');
      final root = LibraryScope.libraryRoot('shared-ID');
      final all = LibraryScope.all();
      final byScope = <LibraryScope, String>{
        platform: 'platform',
        source: 'source',
        root: 'root',
        all: 'all',
      };

      expect(byScope, hasLength(4));
      expect(byScope[LibraryScope.platform('shared-ID')], 'platform');
      expect(byScope[LibraryScope.source('shared-ID')], 'source');
      expect(byScope[LibraryScope.libraryRoot('shared-ID')], 'root');
      expect(byScope[LibraryScope.all()], 'all');
      expect(byScope, isNot(contains(LibraryScope.platform('shared-id'))));
      expect(byScope, isNot(contains(LibraryScope.source(' shared-ID'))));
      expect(byScope, isNot(contains(LibraryScope.libraryRoot('shared-ID-2'))));
    },
  );

  test('LibraryState is value-equal and exposes unmodifiable collections', () {
    final row = libraryRow();
    final state = LibraryState.initial(
      const LibraryScope.all(),
    ).copyWith(games: [row], selectedGameIds: {row.gameId});
    final equivalent = LibraryState.initial(
      const LibraryScope.all(),
    ).copyWith(games: [row], selectedGameIds: {row.gameId});

    expect(state, equivalent);
    expect(() => state.games.add(row), throwsUnsupportedError);
    expect(
      () => state.selectedGameIds.add(GameId('2' * 32)),
      throwsUnsupportedError,
    );
  });

  test('runtime context equality is based on the runtime generation', () {
    const preReady = LibraryRuntimeContext.preReady();
    const ready = LibraryRuntimeContext.ready(
      runtimeInstanceId: RuntimeInstanceId('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'),
    );
    const differentGeneration = LibraryRuntimeContext.ready(
      runtimeInstanceId: RuntimeInstanceId('bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'),
    );

    expect(preReady, isNot(ready));
    expect(ready, isNot(differentGeneration));
    expect(
      ready,
      const LibraryRuntimeContext.ready(
        runtimeInstanceId: RuntimeInstanceId(
          'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
        ),
      ),
    );
  });
}
