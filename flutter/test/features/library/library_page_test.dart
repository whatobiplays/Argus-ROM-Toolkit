import 'dart:async';
import 'dart:ui' show CheckedState, Tristate;

import 'package:argus/core/client/client.dart';
import 'package:argus/features/library/application/library_controller.dart';
import 'package:argus/features/library/library.dart';
import 'package:flutter/material.dart';
import 'package:flutter/semantics.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';

import '../sources/sources_test_fakes.dart';
import 'library_test_fakes.dart';

void main() {
  test('Library width bands honor every exact contract boundary', () {
    expect(libraryWidthClassForWidth(599), LibraryWidthClass.compact);
    expect(libraryWidthClassForWidth(600), LibraryWidthClass.medium);
    expect(libraryWidthClassForWidth(839), LibraryWidthClass.medium);
    expect(libraryWidthClassForWidth(840), LibraryWidthClass.expanded);
    expect(libraryWidthClassForWidth(1199), LibraryWidthClass.expanded);
    expect(libraryWidthClassForWidth(1200), LibraryWidthClass.large);
  });

  testWidgets(
    'Reset All Active is an accessible action only on the All scope',
    (tester) async {
      tester.view.physicalSize = const Size(900, 800);
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.reset);
      final semantics = tester.ensureSemantics();

      final allController = await _readyController(
        FakeLibraryReads(),
        scope: const LibraryScopeAll(),
      );
      addTearDown(allController.dispose);
      await tester.pumpWidget(_libraryHarness(controller: allController));
      await tester.pumpAndSettle();

      final action = find.byKey(
        const ValueKey<String>('library-reset-all-active'),
      );
      expect(action, findsOneWidget);
      expect(
        find.bySemanticsIdentifier('argus.library.reset_all_active.v1'),
        findsOneWidget,
      );
      final actionSemantics = tester.getSemantics(action).getSemanticsData();
      expect(actionSemantics.label, 'Reset All Active');
      expect(actionSemantics.flagsCollection.isButton, isTrue);
      expect(actionSemantics.hasAction(SemanticsAction.tap), isTrue);
      expect(actionSemantics.flagsCollection.isEnabled, Tristate.isTrue);

      final platformController = await _readyController(FakeLibraryReads());
      addTearDown(platformController.dispose);
      await tester.pumpWidget(_libraryHarness(controller: platformController));
      await tester.pumpAndSettle();
      expect(action, findsNothing);

      final preReadyController = LibraryController.preReady(
        scope: const LibraryScopeAll(),
        runtimeContext: const LibraryRuntimeContext.preReady(),
        demandSource: const LibraryReconciliationDemandSource(
          Stream<LibraryReconciliationDemand>.empty(),
        ),
      );
      addTearDown(preReadyController.dispose);
      await tester.pumpWidget(_libraryHarness(controller: preReadyController));
      await tester.pumpAndSettle();
      expect(action, findsOneWidget);
      expect(tester.widget<OutlinedButton>(action).onPressed, isNull);
      final disabledSemantics = tester.getSemantics(action).getSemanticsData();
      expect(disabledSemantics.flagsCollection.isButton, isTrue);
      expect(disabledSemantics.flagsCollection.isEnabled, Tristate.isFalse);
      semantics.dispose();
    },
  );

  testWidgets('Library controls expose stable actionable semantics', (
    tester,
  ) async {
    tester.view.physicalSize = const Size(1000, 900);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.reset);
    final semantics = tester.ensureSemantics();

    final reads = FakeLibraryReads(
      facets: const LibraryFacets(
        platforms: [
          PlatformFacetBucket(platformId: PlatformId.nintendoNes, count: 2),
        ],
        regions: [RegionFacetBucket(region: 'us', count: 2)],
        hydrationStates: [
          HydrationStateFacetBucket(
            hydrationState: HydrationState.hydrated,
            count: 2,
          ),
        ],
        availabilityStates: [
          AvailabilityStateFacetBucket(
            availabilityState: AvailabilityState.available,
            count: 2,
          ),
        ],
      ),
    )..onListGames = (_) => GamePage(items: [libraryRow()]);
    final controller = await _readyController(
      reads,
      scope: const LibraryScopeAll(),
    );
    addTearDown(controller.dispose);
    await tester.pumpWidget(_libraryHarness(controller: controller));
    await tester.pumpAndSettle();

    final search = find.bySemanticsIdentifier('library-search');
    expect(search, findsOneWidget);
    final searchData = tester.getSemantics(search).getSemanticsData();
    expect(searchData.label, 'Search Library');
    expect(searchData.hasAction(SemanticsAction.tap), isTrue);
    expect(searchData.flagsCollection.isTextField, isTrue);

    for (final identifier in [
      'library-sort-field',
      'library-sort-direction',
      'library-view-grid',
      'library-view-list',
      'library-filter-platform-nintendo.nes',
      'library-filter-region-us',
      'library-filter-hydration-hydrated',
      'library-filter-availability-available',
    ]) {
      expect(find.bySemanticsIdentifier(identifier), findsOneWidget);
    }

    final sortField = tester
        .getSemantics(find.bySemanticsIdentifier('library-sort-field'))
        .getSemanticsData();
    expect(sortField.hasAction(SemanticsAction.tap), isTrue);
    expect(sortField.label, 'Title');
    final sortFieldFinder = find.bySemanticsIdentifier('library-sort-field');
    await tester.tap(sortFieldFinder);
    await tester.pumpAndSettle();
    await tester.tap(find.text('Platform').last);
    await tester.pumpAndSettle();
    expect(controller.state.sort.field, LibrarySortField.platform);
    expect(
      tester.getSemantics(sortFieldFinder).getSemanticsData().label,
      'Platform',
    );

    final sortDirectionFinder = find.bySemanticsIdentifier(
      'library-sort-direction',
    );
    final sortDirection = tester
        .getSemantics(sortDirectionFinder)
        .getSemanticsData();
    expect(sortDirection.label, 'Ascending');
    expect(sortDirection.hasAction(SemanticsAction.tap), isTrue);
    await tester.tap(sortDirectionFinder);
    await tester.pumpAndSettle();
    expect(
      tester.getSemantics(sortDirectionFinder).getSemanticsData().label,
      'Descending',
    );

    final grid = find.bySemanticsIdentifier('library-view-grid');
    final list = find.bySemanticsIdentifier('library-view-list');
    expect(
      tester.getSemantics(grid).getSemanticsData().flagsCollection.isSelected,
      Tristate.isTrue,
    );
    expect(
      tester.getSemantics(list).getSemanticsData().flagsCollection.isSelected,
      Tristate.isFalse,
    );
    expect(
      tester
          .getSemantics(list)
          .getSemanticsData()
          .hasAction(SemanticsAction.tap),
      isTrue,
    );
    await tester.tap(list);
    await tester.pumpAndSettle();
    expect(controller.state.viewMode, LibraryViewMode.list);
    expect(
      tester.getSemantics(list).getSemanticsData().flagsCollection.isSelected,
      Tristate.isTrue,
    );
    expect(
      tester.getSemantics(grid).getSemanticsData().flagsCollection.isSelected,
      Tristate.isFalse,
    );

    final filters = [
      (
        'library-filter-platform-nintendo.nes',
        'NES (2)',
        const LibraryFilter(platformIds: ['nintendo.nes']),
      ),
      (
        'library-filter-region-us',
        'US (2)',
        const LibraryFilter(platformIds: ['nintendo.nes'], regions: ['us']),
      ),
      (
        'library-filter-hydration-hydrated',
        'Ready (2)',
        const LibraryFilter(
          platformIds: ['nintendo.nes'],
          regions: ['us'],
          hydrationStates: [HydrationState.hydrated],
        ),
      ),
      (
        'library-filter-availability-available',
        'Available (2)',
        const LibraryFilter(
          platformIds: ['nintendo.nes'],
          regions: ['us'],
          hydrationStates: [HydrationState.hydrated],
          availabilityStates: [AvailabilityState.available],
        ),
      ),
    ];
    for (final (identifier, label, expectedFilters) in filters) {
      final filter = find.bySemanticsIdentifier(identifier);
      final data = tester.getSemantics(filter).getSemanticsData();
      expect(data.label, label);
      expect(data.hasAction(SemanticsAction.tap), isTrue);
      expect(data.flagsCollection.isSelected, Tristate.isFalse);
      await tester.tap(filter);
      await tester.pumpAndSettle();
      expect(controller.state.filters.platformIds, expectedFilters.platformIds);
      expect(controller.state.filters.regions, expectedFilters.regions);
      expect(
        controller.state.filters.hydrationStates,
        expectedFilters.hydrationStates,
      );
      expect(
        controller.state.filters.availabilityStates,
        expectedFilters.availabilityStates,
      );
      expect(
        tester
            .getSemantics(filter)
            .getSemanticsData()
            .flagsCollection
            .isSelected,
        Tristate.isTrue,
      );
    }

    await tester.enterText(search, 'private search phrase');
    await tester.pumpAndSettle();
    expect(find.bySemanticsIdentifier('library-search'), findsOneWidget);
    final updatedSearchData = tester
        .getSemantics(find.bySemanticsIdentifier('library-search'))
        .getSemanticsData();
    expect(updatedSearchData.identifier, 'library-search');
    expect(updatedSearchData.value, 'private search phrase');
    expect(
      find.bySemanticsIdentifier('library-search private search phrase'),
      findsNothing,
    );
    semantics.dispose();
  });

  testWidgets(
    'search filters a selected game and clearing restores the exact query',
    (tester) async {
      tester.view.physicalSize = const Size(1000, 900);
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.reset);

      const gameAId = '11111111111111111111111111111111';
      const gameBId = '22222222222222222222222222222222';
      const gameCId = '33333333333333333333333333333333';
      const scope = LibraryScope.platform('nintendo.snes');
      final gameA = libraryRow(id: gameAId, title: 'Alpha Match');
      final gameB = libraryRow(id: gameBId, title: 'Beta Match');
      final gameC = libraryRow(id: gameCId, title: 'Gamma Other');
      final reads =
          FakeLibraryReads(
              facets: const LibraryFacets(
                platforms: [],
                regions: [RegionFacetBucket(region: 'us', count: 3)],
                hydrationStates: [],
                availabilityStates: [],
              ),
            )
            ..onListGames = (request) => GamePage(
              items: request.searchText == 'Alpha'
                  ? [gameA]
                  : [gameB, gameA, gameC],
            );
      final controller = await _readyController(
        reads,
        sourcesApi: FakeSourcesApi(roots: [fakeRoot()]),
        scope: scope,
        searchDebounce: const Duration(milliseconds: 1),
      );
      addTearDown(controller.dispose);
      await tester.pumpWidget(_libraryHarness(controller: controller));
      await tester.pumpAndSettle();
      expect(controller.state.scope, scope);

      await tester.tap(find.bySemanticsIdentifier('library-view-list'));
      await tester.pumpAndSettle();
      await tester.tap(find.bySemanticsIdentifier('library-sort-field'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Platform').last);
      await tester.pumpAndSettle();
      await tester.tap(find.bySemanticsIdentifier('library-sort-direction'));
      await tester.pumpAndSettle();
      await tester.tap(find.bySemanticsIdentifier('library-filter-region-us'));
      await tester.pumpAndSettle();
      expect(controller.state.filters.platformIds, isEmpty);
      expect(controller.state.filters.regions, ['us']);
      expect(controller.state.filters.hydrationStates, isEmpty);
      expect(controller.state.filters.availabilityStates, isEmpty);
      expect(controller.state.sort.field, LibrarySortField.platform);
      expect(controller.state.sort.direction, LibrarySortDirection.descending);

      expect(controller.state.games.map((game) => game.gameId), [
        gameB.gameId,
        gameA.gameId,
        gameC.gameId,
      ]);

      final gameACard = find.byKey(
        const ValueKey<String>('library-game-$gameAId'),
      );
      await tester.longPress(gameACard);
      await tester.pumpAndSettle();
      expect(controller.state.selectedGameIds, {gameA.gameId});

      await tester.enterText(
        find.byKey(const ValueKey<String>('library-search')),
        'Alpha',
      );
      await tester.pump(const Duration(milliseconds: 2));
      await tester.pumpAndSettle();

      expect(gameACard, findsOneWidget);
      expect(
        find.byKey(const ValueKey<String>('library-game-$gameBId')),
        findsNothing,
      );
      expect(
        find.byKey(const ValueKey<String>('library-game-$gameCId')),
        findsNothing,
      );
      expect(
        tester
            .widget<TextField>(
              find.byKey(const ValueKey<String>('library-search')),
            )
            .controller
            ?.text,
        'Alpha',
      );
      expect(
        tester
            .getSemantics(
              find.bySemanticsIdentifier('library-row-$gameAId-select'),
            )
            .getSemanticsData()
            .flagsCollection
            .isChecked,
        CheckedState.isTrue,
      );
      expect(controller.state.games.map((game) => game.gameId), [gameA.gameId]);
      expect(controller.state.selectedGameIds, {gameA.gameId});
      final searchRequest = reads.requests.last;
      expect(searchRequest.scope, scope);
      expect(searchRequest.searchText, 'Alpha');
      expect(searchRequest.filters.platformIds, isEmpty);
      expect(searchRequest.filters.regions, ['us']);
      expect(searchRequest.filters.hydrationStates, isEmpty);
      expect(searchRequest.filters.availabilityStates, isEmpty);
      expect(searchRequest.sort.field, LibrarySortField.platform);
      expect(searchRequest.sort.direction, LibrarySortDirection.descending);

      await tester.enterText(
        find.byKey(const ValueKey<String>('library-search')),
        '',
      );
      await tester.pump(const Duration(milliseconds: 2));
      await tester.pumpAndSettle();

      expect(gameACard, findsOneWidget);
      expect(
        find.byKey(const ValueKey<String>('library-game-$gameBId')),
        findsOneWidget,
      );
      expect(
        find.byKey(const ValueKey<String>('library-game-$gameCId')),
        findsOneWidget,
      );
      expect(
        tester
            .widget<TextField>(
              find.byKey(const ValueKey<String>('library-search')),
            )
            .controller
            ?.text,
        isEmpty,
      );
      expect(
        tester
            .getSemantics(
              find.bySemanticsIdentifier('library-row-$gameAId-select'),
            )
            .getSemanticsData()
            .flagsCollection
            .isChecked,
        CheckedState.isTrue,
      );
      expect(controller.state.games.map((game) => game.gameId), [
        gameB.gameId,
        gameA.gameId,
        gameC.gameId,
      ]);
      expect(controller.state.selectedGameIds, {gameA.gameId});
      expect(controller.state.scope, scope);
      expect(controller.state.filters.platformIds, isEmpty);
      expect(controller.state.filters.regions, ['us']);
      expect(controller.state.filters.hydrationStates, isEmpty);
      expect(controller.state.filters.availabilityStates, isEmpty);
      expect(controller.state.sort.field, LibrarySortField.platform);
      expect(controller.state.sort.direction, LibrarySortDirection.descending);
      expect(reads.requests.last.searchText, '');
      expect(reads.requests.last.scope, scope);
      expect(reads.requests.last.filters.platformIds, isEmpty);
      expect(reads.requests.last.filters.regions, ['us']);
      expect(reads.requests.last.filters.hydrationStates, isEmpty);
      expect(reads.requests.last.filters.availabilityStates, isEmpty);
      expect(reads.requests.last.sort.field, LibrarySortField.platform);
      expect(
        reads.requests.last.sort.direction,
        LibrarySortDirection.descending,
      );
    },
  );

  testWidgets(
    'reset restores the canonical query without launching a Library refresh',
    (tester) async {
      tester.view.physicalSize = const Size(900, 800);
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.reset);

      final first = libraryRow(id: '11111111111111111111111111111111');
      final reads = FakeLibraryReads()
        ..onListGames = (_) => GamePage(items: [first]);
      final refresh = FakeLibraryRefreshApi();
      final controller = await _readyController(
        reads,
        refreshApi: refresh,
        scope: const LibraryScopeAll(),
        searchDebounce: const Duration(days: 1),
      );
      addTearDown(controller.dispose);
      await tester.pumpWidget(
        _libraryHarness(controller: controller, refreshApi: refresh),
      );
      await tester.pumpAndSettle();

      controller.toggleSelection(first.gameId);
      controller.setScrollOffset(120);
      controller.setViewMode(LibraryViewMode.list);
      controller.setScrollOffset(320);
      await controller.setFilters(const LibraryFilter(regions: ['us']));
      await controller.setSort(
        const LibrarySort(
          field: LibrarySortField.platform,
          direction: LibrarySortDirection.descending,
        ),
      );
      await tester.pumpAndSettle();
      await tester.enterText(
        find.byKey(const ValueKey<String>('library-search')),
        'incidental search',
      );
      await tester.pump();
      expect(controller.state.searchText, 'incidental search');
      expect(controller.state.selectedGameIds, {first.gameId});

      final priorRequestCount = reads.requests.length;
      await tester.tap(
        find.byKey(const ValueKey<String>('library-reset-all-active')),
      );
      await tester.pumpAndSettle();

      expect(controller.state.searchText, isNull);
      expect(controller.state.filters, const LibraryFilter());
      expect(controller.state.sort, const LibrarySort());
      expect(controller.state.viewMode, LibraryViewMode.list);
      expect(controller.state.selectedGameIds, isEmpty);
      expect(controller.state.gridScrollOffset, 0);
      expect(controller.state.listScrollOffset, 0);
      expect(reads.requests, hasLength(priorRequestCount + 1));
      final baselineRequest = reads.requests.last;
      expect(baselineRequest.scope, isA<LibraryScopeAll>());
      expect(baselineRequest.searchText, isNull);
      expect(baselineRequest.filters, const LibraryFilter());
      expect(baselineRequest.sort, const LibrarySort());
      expect(baselineRequest.pageSize, 50);
      expect(
        baselineRequest.viewConsistency,
        LibraryViewConsistency.revisionFenced,
      );
      expect(baselineRequest.cursor, isNull);
      expect(baselineRequest.libraryViewToken, isNull);
      expect(
        controller.pageBoundaryForRow(0)!.queryProfile,
        'AllActiveMembershipBaseline',
      );
      expect(
        tester
            .widget<TextField>(
              find.byKey(const ValueKey<String>('library-search')),
            )
            .controller
            ?.text,
        isEmpty,
      );
      expect(find.byType(GridView), findsNothing);
      expect(refresh.libraryRefreshCalls, 0);
      expect(refresh.gameRefreshTargets, isEmpty);

      await tester.pump(const Duration(days: 1));
      expect(reads.requests, hasLength(priorRequestCount + 1));
    },
  );

  testWidgets('renders bounded rows and compact controls at 2x text scale', (
    tester,
  ) async {
    tester.view.physicalSize = const Size(599, 800);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.reset);

    final reads = FakeLibraryReads();
    reads.onListGames = (_) => GamePage(items: [libraryRow()]);
    final controller = await _readyController(reads);
    addTearDown(controller.dispose);

    await tester.pumpWidget(
      _libraryHarness(
        controller: controller,
        textScaler: const TextScaler.linear(2),
      ),
    );
    await tester.pumpAndSettle();

    expect(
      find.byKey(const ValueKey<String>('library-search')),
      findsOneWidget,
    );
    expect(find.text('Search Library'), findsOneWidget);
    expect(find.text('Test Game'), findsOneWidget);
    expect(find.byType(GridView), findsOneWidget);
    expect(
      tester
          .widget<FilledButton>(
            find.byKey(const ValueKey<String>('library-refresh-selected')),
          )
          .onPressed,
      isNull,
    );
    expect(tester.takeException(), isNull);
  });

  testWidgets('grid card controls are not clipped by their Stack', (
    tester,
  ) async {
    tester.view.physicalSize = const Size(900, 800);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.reset);

    final reads = FakeLibraryReads()
      ..onListGames = (_) => GamePage(items: [libraryRow()]);
    final controller = await _readyController(reads);
    addTearDown(controller.dispose);

    await tester.pumpWidget(_libraryHarness(controller: controller));
    await tester.pumpAndSettle();

    expect(
      tester
          .widgetList<Stack>(find.byType(Stack))
          .any((stack) => stack.clipBehavior == Clip.none),
      isTrue,
    );
  });

  for (final viewMode in LibraryViewMode.values) {
    testWidgets(
      'keeps page and row identifiers independent in ${viewMode.name} semantics',
      (tester) async {
        tester.view.physicalSize = const Size(900, 800);
        tester.view.devicePixelRatio = 1;
        addTearDown(tester.view.reset);
        final semantics = tester.ensureSemantics();

        final first = libraryRow(
          id: '11111111111111111111111111111111',
          title: 'Duplicate title',
        );
        final second = libraryRow(
          id: '22222222222222222222222222222222',
          title: 'Duplicate title',
        );
        final reads = FakeLibraryReads()
          ..onListGames = (request) => request.cursor == null
              ? GamePage(items: [first], nextCursor: 'cursor-1')
              : GamePage(items: [second]);
        final controller = await _readyController(reads);
        addTearDown(controller.dispose);
        await controller.loadMore();
        controller.setViewMode(viewMode);

        await tester.pumpWidget(_libraryHarness(controller: controller));
        await tester.pumpAndSettle();

        final firstPage = controller.pageBoundaryForRow(0)!;
        final secondPage = controller.pageBoundaryForRow(1)!;
        final firstRow = controller.rowCorrelationForIndex(0)!;
        final secondRow = controller.rowCorrelationForIndex(1)!;
        expect(firstRow.gameId, first.gameId);
        expect(secondRow.gameId, second.gameId);
        expect(
          firstRow.semanticsIdentifier,
          isNot(secondRow.semanticsIdentifier),
        );
        expect(
          firstPage.semanticsIdentifier,
          isNot(firstRow.semanticsIdentifier),
        );
        expect(
          secondPage.semanticsIdentifier,
          isNot(secondRow.semanticsIdentifier),
        );

        final firstPageFinder = find.bySemanticsIdentifier(
          firstPage.semanticsIdentifier,
        );
        final firstRowFinder = find.bySemanticsIdentifier(
          firstRow.semanticsIdentifier,
        );
        final secondPageFinder = find.bySemanticsIdentifier(
          secondPage.semanticsIdentifier,
        );
        final secondRowFinder = find.bySemanticsIdentifier(
          secondRow.semanticsIdentifier,
        );
        expect(firstPageFinder, findsOneWidget);
        expect(firstRowFinder, findsOneWidget);
        expect(secondPageFinder, findsOneWidget);
        expect(secondRowFinder, findsOneWidget);

        final firstPageNode = tester.getSemantics(firstPageFinder);
        final firstRowNode = tester.getSemantics(firstRowFinder);
        final secondPageNode = tester.getSemantics(secondPageFinder);
        final secondRowNode = tester.getSemantics(secondRowFinder);
        expect(firstPageNode.identifier, firstPage.semanticsIdentifier);
        expect(secondPageNode.identifier, secondPage.semanticsIdentifier);
        expect(firstRowNode.identifier, firstRow.semanticsIdentifier);
        expect(secondRowNode.identifier, secondRow.semanticsIdentifier);
        expect(firstPageNode.id, isNot(firstRowNode.id));
        expect(secondPageNode.id, isNot(secondRowNode.id));
        expect(firstPageNode.label, isEmpty);
        expect(secondPageNode.label, isEmpty);
        expect(firstRowNode.label, startsWith('Duplicate title, '));
        expect(secondRowNode.label, firstRowNode.label);
        semantics.dispose();
      },
    );
  }

  for (final viewMode in LibraryViewMode.values) {
    testWidgets(
      'exposes later page semantics after virtualized ${viewMode.name} scrolling',
      (tester) async {
        tester.view.physicalSize = const Size(900, 800);
        tester.view.devicePixelRatio = 1;
        addTearDown(tester.view.reset);
        final semantics = tester.ensureSemantics();

        final rows = List<GameLibraryRow>.generate(
          52,
          (index) => libraryRow(
            id: (index + 1).toRadixString(16).padLeft(32, '0'),
            title: 'Game $index',
          ),
        );
        final reads = FakeLibraryReads()
          ..onListGames = (request) => request.cursor == null
              ? GamePage(items: rows.take(50).toList(), nextCursor: 'cursor-1')
              : GamePage(items: rows.skip(50).toList());
        final gamesApi = FakeGamesApi();
        final controller = await _readyController(reads, gamesApi: gamesApi);
        addTearDown(controller.dispose);
        controller.setViewMode(viewMode);

        await tester.pumpWidget(_libraryHarness(controller: controller));
        await tester.pumpAndSettle();

        final gameFifty = rows[50];
        final selectIdentifier = 'library-row-${gameFifty.gameId.value}-select';
        final refreshIdentifier =
            'library-row-${gameFifty.gameId.value}-force-refresh';
        final select = find.bySemanticsIdentifier(selectIdentifier);
        final forceRefresh = find.bySemanticsIdentifier(refreshIdentifier);
        final selectSemantics = find.semantics.byPredicate(
          (node) => node.identifier == selectIdentifier,
        );
        final refreshSemantics = find.semantics.byPredicate(
          (node) => node.identifier == refreshIdentifier,
        );
        expect(controller.state.games, hasLength(50));
        expect(reads.requests, hasLength(1));
        expect(select, findsNothing);
        expect(forceRefresh, findsNothing);
        expect(selectSemantics, findsNothing);
        expect(refreshSemantics, findsNothing);

        final scrollView = viewMode == LibraryViewMode.grid
            ? find.byType(GridView)
            : find.byWidgetPredicate(
                (widget) => widget is ListView && widget.controller != null,
              );
        final scrollable = find.descendant(
          of: scrollView,
          matching: find.byType(Scrollable),
        );
        await tester.drag(scrollable, const Offset(0, -20000));
        await tester.pumpAndSettle();

        expect(reads.requests, hasLength(2));
        expect(controller.state.games, hasLength(rows.length));
        final expectedIds = rows.map((row) => row.gameId).toList();
        final actualIds = controller.state.games
            .map((game) => game.gameId)
            .toList();
        expect(actualIds, expectedIds);
        expect(actualIds.toSet(), hasLength(rows.length));
        expect(controller.state.lastFailure, isNull);
        final pageTwo = controller.pageBoundaryForRow(50)!;
        final rowFifty = controller.rowCorrelationForIndex(50)!;
        expect(pageTwo.pageStatus, LibraryPageStatus.complete);
        expect(pageTwo.hasNextPage, isFalse);
        expect(pageTwo.isFinalPage, isTrue);
        expect(pageTwo.expectedRowCount, rows.length - 50);
        expect(
          find.bySemanticsIdentifier(pageTwo.semanticsIdentifier),
          findsOneWidget,
        );
        expect(
          find.bySemanticsIdentifier(rowFifty.semanticsIdentifier),
          findsOneWidget,
        );
        expect(select, findsOneWidget);
        expect(forceRefresh, findsOneWidget);
        expect(selectSemantics, findsOneWidget);
        expect(refreshSemantics, findsOneWidget);
        final pageTwoNode = tester.getSemantics(
          find.bySemanticsIdentifier(pageTwo.semanticsIdentifier),
        );
        expect(pageTwoNode.identifier, contains('status=complete'));
        expect(pageTwoNode.identifier, contains('hasNext=false'));
        expect(pageTwoNode.identifier, contains('final=true'));
        expect(pageTwoNode.identifier, contains('expectedRows=2'));
        final rowFiftyNode = tester.getSemantics(
          find.bySemanticsIdentifier(rowFifty.semanticsIdentifier),
        );
        final selectNode = tester.getSemantics(select);
        final refreshNode = tester.getSemantics(forceRefresh);
        expect({
          pageTwoNode.id,
          rowFiftyNode.id,
          selectNode.id,
          refreshNode.id,
        }, hasLength(4));
        final selectData = selectNode.getSemanticsData();
        expect(selectData.label, 'Select Game 50');
        expect(selectData.hasAction(SemanticsAction.tap), isTrue);
        expect(controller.state.selectedGameIds, isEmpty);
        final initialCheckedState = selectData.flagsCollection.isChecked;
        tester.semantics.tap(selectSemantics);
        await tester.pumpAndSettle();
        expect(controller.state.selectedGameIds, {gameFifty.gameId});
        expect(
          tester
              .getSemantics(select)
              .getSemanticsData()
              .flagsCollection
              .isChecked,
          isNot(initialCheckedState),
        );

        final refreshNodeAfterSelection = tester.getSemantics(forceRefresh);
        final refreshData = refreshNodeAfterSelection.getSemanticsData();
        expect(refreshData.label, 'Force refresh this Game');
        expect(refreshData.hasAction(SemanticsAction.tap), isTrue);
        tester.semantics.tap(refreshSemantics);
        await tester.pumpAndSettle();
        expect(gamesApi.refreshedGameIds, [gameFifty.gameId]);
        expect(gamesApi.refreshModes, [RefreshMode.force]);

        final builtRows = find.byWidgetPredicate(
          (widget) =>
              widget is Card &&
              widget.key is ValueKey<String> &&
              (widget.key! as ValueKey<String>).value.startsWith(
                'library-game-',
              ),
        );
        final scrollController = viewMode == LibraryViewMode.grid
            ? tester.widget<GridView>(scrollView).controller!
            : tester.widget<ListView>(scrollView).controller!;
        scrollController.jumpTo(0);
        await tester.pumpAndSettle();

        for (var index = 0; index < rows.length; index++) {
          final row = rows[index];
          final card = find.byKey(
            ValueKey<String>('library-game-${row.gameId.value}'),
          );
          await tester.scrollUntilVisible(
            card,
            250,
            scrollable: scrollable,
            maxScrolls: 100,
          );
          await tester.pumpAndSettle();

          expect(card, findsOneWidget);
          expect(
            tester.getRect(card).overlaps(tester.getRect(scrollView)),
            isTrue,
            reason: '${viewMode.name} should show fixture row $index',
          );
          final rowCorrelation = controller.rowCorrelationForIndex(index)!;
          expect(rowCorrelation.gameId, row.gameId);
          final rowSemantics = find.bySemanticsIdentifier(
            rowCorrelation.semanticsIdentifier,
          );
          expect(rowSemantics, findsOneWidget);
          expect(
            tester.getSemantics(rowSemantics).identifier,
            rowCorrelation.semanticsIdentifier,
          );

          final selectFinder = find.bySemanticsIdentifier(
            'library-row-${row.gameId.value}-select',
          );
          final refreshFinder = find.bySemanticsIdentifier(
            'library-row-${row.gameId.value}-force-refresh',
          );
          expect(selectFinder, findsOneWidget);
          expect(refreshFinder, findsOneWidget);
          final selectData = tester
              .getSemantics(selectFinder)
              .getSemanticsData();
          final refreshData = tester
              .getSemantics(refreshFinder)
              .getSemanticsData();
          expect(
            selectData.identifier,
            'library-row-${row.gameId.value}-select',
          );
          expect(selectData.label, 'Select ${row.displayTitle}');
          expect(selectData.hasAction(SemanticsAction.tap), isTrue);
          expect(
            refreshData.identifier,
            'library-row-${row.gameId.value}-force-refresh',
          );
          expect(refreshData.label, 'Force refresh this Game');
          expect(refreshData.hasAction(SemanticsAction.tap), isTrue);
          expect(
            tester.widgetList<Card>(builtRows).length,
            lessThan(rows.length),
          );
        }

        expect(reads.requests, hasLength(2));
        expect(
          controller.state.games.map((game) => game.gameId).toList(),
          expectedIds,
        );
        expect(controller.state.lastFailure, isNull);
        semantics.dispose();
      },
    );
  }

  for (final viewMode in LibraryViewMode.values) {
    testWidgets(
      'row actions remain separately actionable in ${viewMode.name} semantics',
      (tester) async {
        tester.view.physicalSize = const Size(900, 800);
        tester.view.devicePixelRatio = 1;
        addTearDown(tester.view.reset);
        final semantics = tester.ensureSemantics();

        final game = libraryRow(
          id: 'abababababababababababababababab',
          title: 'Actionable Game',
        );
        final reads = FakeLibraryReads()
          ..onListGames = (_) => GamePage(items: [game]);
        final gamesApi = FakeGamesApi();
        final controller = await _readyController(reads, gamesApi: gamesApi);
        addTearDown(controller.dispose);
        controller.setViewMode(viewMode);

        await tester.pumpWidget(_libraryHarness(controller: controller));
        await tester.pumpAndSettle();

        final rowIdentifier = controller
            .rowCorrelationForIndex(0)!
            .semanticsIdentifier;
        final selectIdentifier = 'library-row-${game.gameId.value}-select';
        final refreshIdentifier =
            'library-row-${game.gameId.value}-force-refresh';
        final row = find.bySemanticsIdentifier(rowIdentifier);
        final select = find.bySemanticsIdentifier(selectIdentifier);
        final forceRefresh = find.bySemanticsIdentifier(refreshIdentifier);

        expect(row, findsOneWidget);
        expect(select, findsOneWidget);
        expect(forceRefresh, findsOneWidget);
        final rowNode = tester.getSemantics(row);
        final selectNode = tester.getSemantics(select);
        final forceRefreshNode = tester.getSemantics(forceRefresh);
        expect(rowNode.id, isNot(selectNode.id));
        expect(rowNode.id, isNot(forceRefreshNode.id));
        expect(selectNode.id, isNot(forceRefreshNode.id));
        expect(
          rowNode.getSemanticsData().label,
          'Actionable Game, Nintendo Entertainment System',
        );
        expect(
          rowNode.getSemanticsData().hasAction(SemanticsAction.tap),
          isTrue,
        );
        expect(
          rowNode.getSemanticsData().hasAction(SemanticsAction.longPress),
          isTrue,
        );

        final selectData = selectNode.getSemanticsData();
        expect(selectData.label, 'Select Actionable Game');
        expect(selectData.hasAction(SemanticsAction.tap), isTrue);
        expect(controller.state.selectedGameIds, isEmpty);
        final initialCheckedState = selectData.flagsCollection.isChecked;
        await tester.tap(select);
        await tester.pumpAndSettle();
        expect(controller.state.selectedGameIds, {game.gameId});
        expect(
          tester
              .getSemantics(select)
              .getSemanticsData()
              .flagsCollection
              .isChecked,
          isNot(initialCheckedState),
        );

        final refreshData = tester
            .getSemantics(forceRefresh)
            .getSemanticsData();
        expect(refreshData.label, 'Force refresh this Game');
        expect(refreshData.hasAction(SemanticsAction.tap), isTrue);
        final refreshButton = find.descendant(
          of: forceRefresh,
          matching: find.byType(IconButton),
        );
        expect(refreshButton, findsOneWidget);
        await tester.tap(refreshButton);
        await tester.pumpAndSettle();
        expect(gamesApi.refreshedGameIds, [game.gameId]);
        expect(gamesApi.refreshModes, [RefreshMode.force]);
        semantics.dispose();
      },
    );
  }

  for (final viewMode in LibraryViewMode.values) {
    testWidgets(
      'row activation follows touch, semantics, and keyboard behavior in ${viewMode.name}',
      (tester) async {
        tester.view.physicalSize = const Size(900, 800);
        tester.view.devicePixelRatio = 1;
        addTearDown(tester.view.reset);
        final semantics = tester.ensureSemantics();

        final gameA = libraryRow(
          id: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
          title: 'Game A',
        );
        final gameB = libraryRow(
          id: 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
          title: 'Game B',
        );
        final gameC = libraryRow(
          id: 'cccccccccccccccccccccccccccccccc',
          title: 'Game C',
        );
        final reads = FakeLibraryReads()
          ..onListGames = (_) => GamePage(items: [gameA, gameB, gameC]);
        final controller = await _readyController(reads);
        addTearDown(controller.dispose);
        controller.setViewMode(viewMode);
        final openedGameIds = <GameId>[];

        await tester.pumpWidget(
          _libraryHarness(
            controller: controller,
            onOpenGame: openedGameIds.add,
          ),
        );
        await tester.pumpAndSettle();

        Finder cardFor(GameLibraryRow game) =>
            find.byKey(ValueKey<String>('library-game-${game.gameId.value}'));

        final rowA = controller.rowCorrelationForIndex(0)!;
        final rowB = controller.rowCorrelationForIndex(1)!;
        final rowC = controller.rowCorrelationForIndex(2)!;
        expect(
          [rowA.gameId, rowB.gameId, rowC.gameId],
          [gameA.gameId, gameB.gameId, gameC.gameId],
        );
        expect({
          rowA.semanticsIdentifier,
          rowB.semanticsIdentifier,
          rowC.semanticsIdentifier,
        }, hasLength(3));
        final rowASemantics = find.semantics.byPredicate(
          (node) => node.identifier == rowA.semanticsIdentifier,
        );
        final rowBSemantics = find.semantics.byPredicate(
          (node) => node.identifier == rowB.semanticsIdentifier,
        );
        final rowCSemantics = find.semantics.byPredicate(
          (node) => node.identifier == rowC.semanticsIdentifier,
        );

        expect(cardFor(gameA), findsOneWidget);
        expect(cardFor(gameB), findsOneWidget);
        expect(cardFor(gameC), findsOneWidget);
        expect(rowASemantics, findsOneWidget);
        expect(rowBSemantics, findsOneWidget);
        expect(rowCSemantics, findsOneWidget);

        await tester.tap(cardFor(gameA));
        await tester.pumpAndSettle();
        expect(openedGameIds, [gameA.gameId]);
        expect(controller.state.selectedGameIds, isEmpty);

        tester.semantics.tap(rowASemantics);
        await tester.pumpAndSettle();
        expect(openedGameIds, [gameA.gameId, gameA.gameId]);
        expect(controller.state.selectedGameIds, isEmpty);

        await tester.longPress(cardFor(gameA));
        await tester.pumpAndSettle();
        expect(controller.state.selectedGameIds, {gameA.gameId});

        tester.semantics.tap(rowBSemantics);
        await tester.pumpAndSettle();
        expect(controller.state.selectedGameIds, {gameA.gameId, gameB.gameId});
        expect(openedGameIds, [gameA.gameId, gameA.gameId]);

        await tester.tap(cardFor(gameB));
        await tester.pumpAndSettle();
        expect(controller.state.selectedGameIds, {gameA.gameId});
        expect(openedGameIds, [gameA.gameId, gameA.gameId]);

        tester.semantics.tap(rowBSemantics);
        await tester.pumpAndSettle();
        expect(controller.state.selectedGameIds, {gameA.gameId, gameB.gameId});

        await tester.tap(cardFor(gameB));
        await tester.pumpAndSettle();
        expect(controller.state.selectedGameIds, {gameA.gameId});
        final rowBInkWell = find.descendant(
          of: cardFor(gameB),
          matching: find.byType(InkWell),
        );
        Focus.of(tester.element(rowBInkWell.first)).requestFocus();
        await tester.pumpAndSettle();
        await tester.sendKeyEvent(LogicalKeyboardKey.enter);
        await tester.pumpAndSettle();
        expect(openedGameIds, [gameA.gameId, gameA.gameId, gameB.gameId]);
        expect(controller.state.selectedGameIds, {gameA.gameId});

        await tester.sendKeyEvent(LogicalKeyboardKey.space);
        await tester.pumpAndSettle();
        expect(controller.state.selectedGameIds, {gameA.gameId, gameB.gameId});
        expect(openedGameIds, [gameA.gameId, gameA.gameId, gameB.gameId]);

        for (final toggleKey in [
          LogicalKeyboardKey.controlLeft,
          LogicalKeyboardKey.metaLeft,
        ]) {
          controller.clearSelection();
          await tester.pumpAndSettle();
          await tester.sendKeyDownEvent(toggleKey);
          await tester.tap(cardFor(gameC));
          await tester.sendKeyUpEvent(toggleKey);
          await tester.pumpAndSettle();
          expect(controller.state.selectedGameIds, {gameC.gameId});
          expect(openedGameIds, [gameA.gameId, gameA.gameId, gameB.gameId]);
        }

        controller.clearSelection();
        await tester.pumpAndSettle();
        await tester.longPress(cardFor(gameA));
        await tester.pumpAndSettle();
        await tester.sendKeyDownEvent(LogicalKeyboardKey.shiftLeft);
        await tester.tap(cardFor(gameC));
        await tester.sendKeyUpEvent(LogicalKeyboardKey.shiftLeft);
        await tester.pumpAndSettle();
        expect(controller.state.selectedGameIds, {
          gameA.gameId,
          gameB.gameId,
          gameC.gameId,
        });
        expect(controller.rowCorrelationForIndex(1)!.gameId, gameB.gameId);
        expect(
          find.bySemanticsIdentifier(rowB.semanticsIdentifier),
          findsOneWidget,
        );
        expect(openedGameIds, [gameA.gameId, gameA.gameId, gameB.gameId]);
        expect(tester.takeException(), isNull);
        semantics.dispose();
      },
    );
  }

  testWidgets('first-page loading and failure boundaries are inspectable', (
    tester,
  ) async {
    tester.view.physicalSize = const Size(900, 800);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.reset);
    final semantics = tester.ensureSemantics();

    final response = Completer<GamePage>();
    final reads = FakeLibraryReads()..onListGames = (_) => response.future;
    final controller = await _readyController(reads, initialize: false);
    addTearDown(controller.dispose);
    final load = controller.initialize();

    await tester.pumpWidget(_libraryHarness(controller: controller));
    await tester.pump();
    final loadingPage = controller.emptyStatePageBoundaries.single;
    expect(loadingPage.pageStatus, LibraryPageStatus.loading);
    expect(loadingPage.expectedRowCount, isNull);
    expect(
      find.bySemanticsIdentifier(loadingPage.semanticsIdentifier),
      findsOneWidget,
    );

    response.completeError(
      libraryApplicationFailure('ARGUS.V1.LIBRARY.READ_FAILED'),
    );
    await load;
    await tester.pumpAndSettle();
    final failedPage = controller.emptyStatePageBoundaries.single;
    expect(failedPage.pageStatus, LibraryPageStatus.failed);
    expect(failedPage.expectedRowCount, isNull);
    expect(
      find.bySemanticsIdentifier(failedPage.semanticsIdentifier),
      findsOneWidget,
    );
    semantics.dispose();
  });

  testWidgets('continuation loading and failure boundaries preserve rows', (
    tester,
  ) async {
    tester.view.physicalSize = const Size(900, 800);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.reset);
    final semantics = tester.ensureSemantics();

    final first = libraryRow(id: '11111111111111111111111111111111');
    final response = Completer<GamePage>();
    final reads = FakeLibraryReads()
      ..onListGames = (request) => request.cursor == null
          ? GamePage(items: [first], nextCursor: 'cursor-1')
          : response.future;
    final controller = await _readyController(reads);
    addTearDown(controller.dispose);
    await tester.pumpWidget(_libraryHarness(controller: controller));
    await tester.pumpAndSettle();

    final acceptedRowIdentifier = controller
        .rowCorrelationForIndex(0)!
        .semanticsIdentifier;
    final load = controller.loadMore();
    await tester.pump();
    final loadingPage = controller.trailingPageBoundaries.single;
    expect(loadingPage.pageStatus, LibraryPageStatus.loading);
    expect(loadingPage.pageOrdinal, 2);
    expect(loadingPage.expectedRowCount, isNull);
    expect(
      find.bySemanticsIdentifier(loadingPage.semanticsIdentifier),
      findsOneWidget,
    );
    expect(controller.state.games, [first]);

    response.completeError(
      libraryApplicationFailure('ARGUS.V1.LIBRARY.READ_FAILED'),
    );
    await load;
    await tester.pumpAndSettle();
    final failedPage = controller.trailingPageBoundaries.single;
    expect(failedPage.pageStatus, LibraryPageStatus.failed);
    expect(failedPage.observationId, loadingPage.observationId);
    expect(failedPage.pageOrdinal, 2);
    expect(failedPage.expectedRowCount, isNull);
    expect(
      find.bySemanticsIdentifier(failedPage.semanticsIdentifier),
      findsOneWidget,
    );
    expect(controller.state.games, [first]);
    expect(
      controller.rowCorrelationForIndex(0)!.observationId,
      failedPage.observationId,
    );

    for (var attempt = 0; attempt < 3; attempt++) {
      await controller.loadMore();
    }
    await tester.pumpAndSettle();
    expect(reads.requests, hasLength(2));
    expect(
      controller.rowCorrelationForIndex(0)!.semanticsIdentifier,
      acceptedRowIdentifier,
    );
    expect(
      controller.trailingPageBoundaries.single.semanticsIdentifier,
      failedPage.semanticsIdentifier,
    );
    expect(
      find.bySemanticsIdentifier(failedPage.semanticsIdentifier),
      findsOneWidget,
    );
    semantics.dispose();
  });

  testWidgets('completed empty pages have inspectable, separate boundaries', (
    tester,
  ) async {
    tester.view.physicalSize = const Size(900, 800);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.reset);
    final semantics = tester.ensureSemantics();

    final emptyFirstReads = FakeLibraryReads()
      ..onListGames = (_) => const GamePage(items: []);
    final emptyFirstController = await _readyController(emptyFirstReads);
    addTearDown(emptyFirstController.dispose);
    await tester.pumpWidget(_libraryHarness(controller: emptyFirstController));
    await tester.pumpAndSettle();
    final emptyFirst = emptyFirstController.emptyStatePageBoundaries.single;
    expect(emptyFirst.pageStatus, LibraryPageStatus.complete);
    expect(emptyFirst.expectedRowCount, 0);
    expect(
      find.bySemanticsIdentifier(emptyFirst.semanticsIdentifier),
      findsOneWidget,
    );

    final first = libraryRow(id: '11111111111111111111111111111111');
    final terminalReads = FakeLibraryReads()
      ..onListGames = (request) => request.cursor == null
          ? GamePage(items: [first], nextCursor: 'cursor-1')
          : const GamePage(items: []);
    final terminalController = await _readyController(terminalReads);
    addTearDown(terminalController.dispose);
    await terminalController.loadMore();
    await tester.pumpWidget(_libraryHarness(controller: terminalController));
    await tester.pumpAndSettle();
    final terminalPage = terminalController.trailingPageBoundaries.single;
    expect(terminalPage.pageStatus, LibraryPageStatus.complete);
    expect(terminalPage.pageOrdinal, 2);
    expect(terminalPage.expectedRowCount, 0);
    expect(terminalController.rowCorrelationForIndex(1), isNull);
    expect(
      find.bySemanticsIdentifier(terminalPage.semanticsIdentifier),
      findsOneWidget,
    );
    expect(terminalController.state.games, [first]);
    semantics.dispose();
  });

  testWidgets(
    'StaleView continuation keeps old failure and fresh loading semantics separate',
    (tester) async {
      tester.view.physicalSize = const Size(900, 800);
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.reset);
      final semantics = tester.ensureSemantics();

      final first = libraryRow(id: '11111111111111111111111111111111');
      final refreshed = libraryRow(id: '22222222222222222222222222222222');
      final recoveryResponse = Completer<GamePage>();
      final recoveryStarted = Completer<void>();
      final recovered = Completer<void>();
      var firstPageRequests = 0;
      late final FakeLibraryReads reads;
      reads = FakeLibraryReads()
        ..onListGames = (request) {
          if (request.cursor != null) {
            throw libraryApplicationFailure('ARGUS.V1.LIBRARY.STALE_VIEW');
          }
          firstPageRequests++;
          if (firstPageRequests == 1) {
            return GamePage(items: [first], nextCursor: 'cursor-1');
          }
          if (firstPageRequests == 2) {
            recoveryStarted.complete();
            return recoveryResponse.future;
          }
          return GamePage(items: [refreshed]);
        };
      final controller = await _readyController(reads);
      addTearDown(controller.dispose);
      controller.addListener(() {
        if (controller.state.games.any(
              (row) => row.gameId == refreshed.gameId,
            ) &&
            !recovered.isCompleted) {
          recovered.complete();
        }
      });

      await tester.pumpWidget(_libraryHarness(controller: controller));
      await tester.pumpAndSettle();
      final acceptedRow = controller.rowCorrelationForIndex(0)!;
      final load = controller.loadMore();
      await load;
      await recoveryStarted.future;
      await tester.pump();

      expect(controller.state.games, [first]);
      expect(
        controller.rowCorrelationForIndex(0)!.semanticsIdentifier,
        acceptedRow.semanticsIdentifier,
      );
      final boundaries = controller.trailingPageBoundaries;
      expect(boundaries, hasLength(2));
      expect(boundaries.map((page) => page.pageStatus), [
        LibraryPageStatus.failed,
        LibraryPageStatus.loading,
      ]);
      expect(boundaries.first.observationId, acceptedRow.observationId);
      expect(boundaries.first.pageOrdinal, 2);
      expect(boundaries.last.observationId, isNot(acceptedRow.observationId));
      for (final boundary in boundaries) {
        expect(
          find.bySemanticsIdentifier(boundary.semanticsIdentifier),
          findsOneWidget,
        );
        expect(
          tester
              .getSemantics(
                find.bySemanticsIdentifier(boundary.semanticsIdentifier),
              )
              .identifier,
          boundary.semanticsIdentifier,
        );
      }
      expect(
        find.bySemanticsIdentifier(acceptedRow.semanticsIdentifier),
        findsOneWidget,
      );

      recoveryResponse.complete(GamePage(items: [refreshed]));
      await recovered.future;
      await tester.pumpAndSettle();
      final refreshedRow = controller.rowCorrelationForIndex(0)!;
      expect(refreshedRow.observationId, isNot(acceptedRow.observationId));
      expect(
        find.bySemanticsIdentifier(acceptedRow.semanticsIdentifier),
        findsNothing,
      );
      expect(
        find.bySemanticsIdentifier(refreshedRow.semanticsIdentifier),
        findsOneWidget,
      );
      semantics.dispose();
    },
  );

  testWidgets('keeps 10,000-plus baseline rows lazy in Grid and List', (
    tester,
  ) async {
    tester.view.physicalSize = const Size(900, 800);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.reset);

    const totalRows = 10050;
    final rows = List<GameLibraryRow>.generate(
      totalRows,
      (index) => libraryRow(
        id: (index + 1).toRadixString(16).padLeft(32, '0'),
        title: 'Game $index',
      ),
    );
    final reads = FakeLibraryReads()
      ..onListGames = (request) {
        final start = request.cursor == null
            ? 0
            : int.parse(request.cursor!.substring('cursor-'.length));
        final items = rows
            .skip(start)
            .take(LibraryController.pageSize)
            .toList();
        final end = start + items.length;
        return GamePage(
          items: items,
          nextCursor: end < rows.length ? 'cursor-$end' : null,
        );
      };
    final controller = await _readyController(
      reads,
      scope: const LibraryScopeAll(),
      sourcesApi: FakeSourcesApi(roots: [fakeRoot()]),
    );
    addTearDown(controller.dispose);
    await controller.resetAllActive();
    for (
      var loaded = LibraryController.pageSize;
      loaded < totalRows;
      loaded += LibraryController.pageSize
    ) {
      await controller.loadMore();
    }
    expect(controller.state.games, hasLength(totalRows));

    final semantics = tester.ensureSemantics();
    for (final viewMode in LibraryViewMode.values) {
      controller.setViewMode(viewMode);
      await tester.pumpWidget(_libraryHarness(controller: controller));
      await tester.pumpAndSettle();

      final builtRows = find.byWidgetPredicate(
        (widget) =>
            widget is Card &&
            widget.key is ValueKey<String> &&
            (widget.key! as ValueKey<String>).value.startsWith('library-game-'),
      );
      expect(tester.widgetList<Card>(builtRows).length, lessThan(totalRows));
      expect(
        find.byType(GridView),
        viewMode == LibraryViewMode.grid ? findsOneWidget : findsNothing,
      );
      expect(
        controller.pageBoundaryForRow(0)!.queryProfile,
        'AllActiveMembershipBaseline',
      );
      final firstPage = controller.pageBoundaryForRow(0)!;
      final lastRow = controller.rowCorrelationForIndex(totalRows - 1)!;
      expect(lastRow.gameId, rows.last.gameId);
      expect(lastRow.pageOrdinal, 201);
      expect(lastRow.rowOrdinalWithinPage, 50);
      expect(
        find.bySemanticsIdentifier(firstPage.semanticsIdentifier),
        findsOneWidget,
      );
      expect(
        find.bySemanticsIdentifier(lastRow.semanticsIdentifier),
        findsNothing,
      );
    }
    semantics.dispose();
  });

  testWidgets('Grid and List storage keys use value identities', (
    tester,
  ) async {
    tester.view.physicalSize = const Size(900, 800);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.reset);

    final reads = FakeLibraryReads()
      ..onListGames = (_) =>
          GamePage(items: [libraryRow(id: '11111111111111111111111111111111')]);
    final controller = await _readyController(
      reads,
      scope: const LibraryScopeAll(),
      sourcesApi: FakeSourcesApi(roots: [fakeRoot()]),
    );
    addTearDown(controller.dispose);
    controller.setViewMode(LibraryViewMode.grid);
    await tester.pumpWidget(_libraryHarness(controller: controller));
    await tester.pumpAndSettle();

    final gridKey =
        _libraryLayoutStorageKey(tester, LibraryViewMode.grid)
            as PageStorageKey<(String, int, int)>;
    expect(gridKey.value, (
      'grid',
      controller.pageStorageInstanceId,
      controller.scrollResetGeneration,
    ));
    expect(gridKey.value.$1, isA<String>());
    expect(gridKey.value.$2, isA<int>());
    expect(gridKey.value.$3, isA<int>());

    controller.setViewMode(LibraryViewMode.list);
    await tester.pumpAndSettle();
    final listKey =
        _libraryLayoutStorageKey(tester, LibraryViewMode.list)
            as PageStorageKey<(String, int, int)>;
    expect(listKey.value, (
      'list',
      controller.pageStorageInstanceId,
      controller.scrollResetGeneration,
    ));

    await tester.pumpWidget(_libraryHarness(controller: controller));
    await tester.pumpAndSettle();
    expect(_libraryLayoutStorageKey(tester, LibraryViewMode.list), listKey);
    controller.setViewMode(LibraryViewMode.grid);
    await tester.pumpAndSettle();
    expect(_libraryLayoutStorageKey(tester, LibraryViewMode.grid), gridKey);
  });

  testWidgets(
    'Grid and List restore independently and replacement rejects saved offsets',
    (tester) async {
      tester.view.physicalSize = const Size(900, 800);
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.reset);

      final rows = List<GameLibraryRow>.generate(
        150,
        (index) => libraryRow(
          id: (index + 1).toRadixString(16).padLeft(32, '0'),
          title: 'Game $index',
        ),
      );
      FakeLibraryReads readsForRows() {
        final reads = FakeLibraryReads();
        reads.onListGames = (request) {
          final start = request.cursor == null
              ? 0
              : int.parse(request.cursor!.substring('cursor-'.length));
          final items = rows
              .skip(start)
              .take(LibraryController.pageSize)
              .toList();
          final end = start + items.length;
          return GamePage(
            items: items,
            nextCursor: end < rows.length ? 'cursor-$end' : null,
          );
        };
        return reads;
      }

      Future<LibraryController> loadedController() async {
        final controller = await _readyController(
          readsForRows(),
          scope: const LibraryScopeAll(),
          sourcesApi: FakeSourcesApi(roots: [fakeRoot()]),
        );
        for (
          var loaded = controller.state.games.length;
          loaded < rows.length;
          loaded += LibraryController.pageSize
        ) {
          await controller.loadMore();
        }
        return controller;
      }

      final first = await loadedController();
      addTearDown(first.dispose);
      expect(first.state.games, hasLength(rows.length));
      first.setViewMode(LibraryViewMode.grid);
      expect(first.state.viewMode, LibraryViewMode.grid);
      final scope = const LibraryScopeAll();
      final selectedControllerProvider =
          NotifierProvider<_LibraryControllerSelection, LibraryController>(
            () => _LibraryControllerSelection(first),
          );
      final bucket = PageStorageBucket();
      late ProviderContainer providerContainer;

      await tester.pumpWidget(
        ProviderScope(
          overrides: [
            libraryControllerProvider(
              scope,
            ).overrideWith((ref) => ref.watch(selectedControllerProvider)),
          ],
          child: Builder(
            builder: (context) {
              providerContainer = ProviderScope.containerOf(context);
              return MaterialApp(
                home: PageStorage(
                  bucket: bucket,
                  child: LibraryPage(
                    scope: scope,
                    onOpenAll: () {},
                    onOpenSources: () {},
                    onOpenGame: (_) {},
                    onOpenJob: (_) {},
                  ),
                ),
              );
            },
          ),
        ),
      );
      await tester.pumpAndSettle();
      expect(
        providerContainer.read(libraryControllerProvider(scope)),
        same(first),
      );
      expect(
        providerContainer.read(libraryControllerProvider(scope)).state.games,
        hasLength(rows.length),
      );
      expect(
        providerContainer.read(libraryControllerProvider(scope)).state.viewMode,
        LibraryViewMode.grid,
      );
      expect(
        providerContainer.read(libraryControllerProvider(scope)).state.phase,
        LibraryLoadPhase.ready,
      );
      final pageState = tester.state(find.byType(LibraryPage));
      expect(find.byType(GridView), findsOneWidget);

      final gridController = tester
          .widget<GridView>(find.byType(GridView))
          .controller!;
      gridController.jumpTo(420);
      await tester.pumpAndSettle();
      expect(gridController.offset, 420);
      final oldGridKey = _libraryLayoutStorageKey(tester, LibraryViewMode.grid);

      first.setViewMode(LibraryViewMode.list);
      await tester.pumpAndSettle();
      final listController = tester
          .widget<ListView>(
            find.byWidgetPredicate(
              (widget) => widget is ListView && widget.controller != null,
            ),
          )
          .controller!;
      listController.jumpTo(500);
      await tester.pumpAndSettle();
      expect(listController.offset, 500);
      final oldListKey = _libraryLayoutStorageKey(tester, LibraryViewMode.list);

      first.setViewMode(LibraryViewMode.grid);
      await tester.pumpAndSettle();
      expect(gridController.offset, 420);
      first.setViewMode(LibraryViewMode.list);
      await tester.pumpAndSettle();
      expect(listController.offset, 500);

      final replacement = await loadedController();
      addTearDown(replacement.dispose);
      replacement.setViewMode(LibraryViewMode.list);
      expect(replacement.scrollResetGeneration, first.scrollResetGeneration);
      providerContainer
          .read(selectedControllerProvider.notifier)
          .replace(replacement);
      await tester.pumpAndSettle();

      expect(tester.state(find.byType(LibraryPage)), same(pageState));
      expect(
        _libraryLayoutStorageKey(tester, LibraryViewMode.list),
        isNot(oldListKey),
      );
      expect(listController.offset, 0);

      replacement.setViewMode(LibraryViewMode.grid);
      await tester.pumpAndSettle();
      expect(
        _libraryLayoutStorageKey(tester, LibraryViewMode.grid),
        isNot(oldGridKey),
      );
      expect(gridController.offset, 0);
    },
  );

  testWidgets('reset returns both attached layouts to their first row', (
    tester,
  ) async {
    tester.view.physicalSize = const Size(900, 800);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.reset);

    final rows = List<GameLibraryRow>.generate(
      150,
      (index) => libraryRow(
        id: (index + 1).toRadixString(16).padLeft(32, '0'),
        title: 'Game $index',
      ),
    );
    final reads = FakeLibraryReads()
      ..onListGames = (request) {
        final start = request.cursor == null
            ? 0
            : int.parse(request.cursor!.substring('cursor-'.length));
        final items = rows
            .skip(start)
            .take(LibraryController.pageSize)
            .toList();
        final end = start + items.length;
        return GamePage(
          items: items,
          nextCursor: end < rows.length ? 'cursor-$end' : null,
        );
      };
    final controller = await _readyController(
      reads,
      scope: const LibraryScopeAll(),
      sourcesApi: FakeSourcesApi(roots: [fakeRoot()]),
    );
    addTearDown(controller.dispose);
    await tester.pumpWidget(_libraryHarness(controller: controller));
    await tester.pumpAndSettle();
    final preResetGridKey = tester.widget<GridView>(find.byType(GridView)).key;
    await controller.resetAllActive();
    await tester.pumpAndSettle();

    for (final viewMode in LibraryViewMode.values) {
      controller.setViewMode(viewMode);
      for (
        var loaded = controller.state.games.length;
        loaded < rows.length;
        loaded += LibraryController.pageSize
      ) {
        await controller.loadMore();
      }
      await tester.pumpAndSettle();

      final keyBeforeReset = _libraryLayoutStorageKey(tester, viewMode);

      final scrollController = viewMode == LibraryViewMode.grid
          ? tester.widget<GridView>(find.byType(GridView)).controller!
          : tester
                .widget<ListView>(
                  find.byWidgetPredicate(
                    (widget) => widget is ListView && widget.controller != null,
                  ),
                )
                .controller!;
      scrollController.jumpTo(500);
      await tester.pump();
      expect(scrollController.offset, 500);

      await tester.tap(
        find.byKey(const ValueKey<String>('library-reset-all-active')),
      );
      await tester.pumpAndSettle();

      expect(_libraryLayoutStorageKey(tester, viewMode), isNot(keyBeforeReset));
      expect(controller.state.viewMode, viewMode);
      expect(controller.state.games, hasLength(LibraryController.pageSize));
      expect(controller.state.gridScrollOffset, 0);
      expect(controller.state.listScrollOffset, 0);
      expect(scrollController.hasClients, isTrue);
      expect(scrollController.offset, 0);
    }

    final replacement = await _readyController(
      reads,
      scope: const LibraryScopeAll(),
      sourcesApi: FakeSourcesApi(roots: [fakeRoot()]),
    );
    addTearDown(replacement.dispose);
    await tester.pumpWidget(_libraryHarness(controller: replacement));
    await tester.pumpAndSettle();
    expect(
      tester.widget<GridView>(find.byType(GridView)).key,
      isNot(preResetGridKey),
    );
  });

  testWidgets('library refresh fake failures reach the toolbar error path', (
    tester,
  ) async {
    tester.view.physicalSize = const Size(900, 800);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.reset);

    final reads = FakeLibraryReads()
      ..onListGames = (_) => GamePage(items: [libraryRow()]);
    final refresh = FakeLibraryRefreshApi()
      ..failure = const TransportFailure('refresh failed');
    final controller = await _readyController(reads, refreshApi: refresh);
    addTearDown(controller.dispose);

    await tester.pumpWidget(
      _libraryHarness(controller: controller, refreshApi: refresh),
    );
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const ValueKey<String>('library-refresh')));
    await tester.pump();

    expect(find.text('refresh failed'), findsOneWidget);
    expect(refresh.failure, isNull);
  });

  testWidgets(
    'keeps usable rows visible while reconciliation is still loading',
    (tester) async {
      tester.view.physicalSize = const Size(900, 800);
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.reset);

      final pendingRefresh = Completer<GamePage>();
      var listCalls = 0;
      final reads = FakeLibraryReads()
        ..onListGames = (_) {
          listCalls++;
          if (listCalls == 1) return GamePage(items: [libraryRow()]);
          return pendingRefresh.future;
        };
      final demands = StreamController<LibraryReconciliationDemand>.broadcast();
      addTearDown(demands.close);
      final controller = await _readyController(
        reads,
        demandSource: LibraryReconciliationDemandSource(demands.stream),
      );
      addTearDown(controller.dispose);

      await tester.pumpWidget(_libraryHarness(controller: controller));
      await tester.pumpAndSettle();
      expect(find.text('Test Game'), findsOneWidget);

      demands.add(const LibraryReconciliationDemand.listChanged());
      await tester.pump();
      await tester.pump();

      expect(reads.requests, hasLength(2));
      expect(find.text('Test Game'), findsOneWidget);
      expect(find.byType(CircularProgressIndicator), findsOneWidget);

      pendingRefresh.complete(
        GamePage(items: [libraryRow(title: 'Updated Game')]),
      );
      await tester.pumpAndSettle();

      expect(find.text('Test Game'), findsNothing);
      expect(find.text('Updated Game'), findsOneWidget);
    },
  );
}

Future<LibraryController> _readyController(
  FakeLibraryReads reads, {
  FakeLibraryRefreshApi? refreshApi,
  FakeGamesApi? gamesApi,
  FakeSourcesApi? sourcesApi,
  LibraryReconciliationDemandSource? demandSource,
  LibraryScope scope = const LibraryScope.platform('nintendo.nes'),
  Duration? searchDebounce,
  bool initialize = true,
}) async {
  final controller = LibraryController(
    reads: reads,
    sources: sourcesApi ?? FakeSourcesApi(),
    refreshApi: refreshApi ?? FakeLibraryRefreshApi(),
    gamesApi: gamesApi ?? FakeGamesApi(),
    scope: scope,
    runtimeContext: readyLibraryRuntimeContext,
    demandSource:
        demandSource ??
        const LibraryReconciliationDemandSource(
          Stream<LibraryReconciliationDemand>.empty(),
        ),
    searchDebounce: searchDebounce ?? LibraryController.defaultSearchDebounce,
  );
  if (initialize) await controller.initialize();
  return controller;
}

Widget _libraryHarness({
  required LibraryController controller,
  TextScaler? textScaler,
  LibraryRefreshApi? refreshApi,
  void Function(GameId gameId)? onOpenGame,
}) => ProviderScope(
  key: ObjectKey(controller),
  overrides: [
    libraryControllerProvider(
      controller.state.scope,
    ).overrideWithValue(controller),
    if (refreshApi != null)
      libraryRefreshApiProvider.overrideWithValue(refreshApi),
  ],
  child: MediaQuery(
    data: MediaQueryData(textScaler: textScaler ?? const TextScaler.linear(1)),
    child: MaterialApp(
      home: LibraryPage(
        scope: controller.state.scope,
        onOpenAll: () {},
        onOpenSources: () {},
        onOpenGame: onOpenGame ?? (_) {},
        onOpenJob: (_) {},
      ),
    ),
  ),
);

Key _libraryLayoutStorageKey(WidgetTester tester, LibraryViewMode viewMode) {
  if (viewMode == LibraryViewMode.grid) {
    return tester.widget<GridView>(find.byType(GridView)).key!;
  }
  return tester
      .widget<ListView>(
        find.byWidgetPredicate(
          (widget) => widget is ListView && widget.controller != null,
        ),
      )
      .key!;
}

class _LibraryControllerSelection extends Notifier<LibraryController> {
  _LibraryControllerSelection(this.initialController);

  final LibraryController initialController;

  @override
  LibraryController build() => initialController;

  void replace(LibraryController controller) {
    state = controller;
  }
}
