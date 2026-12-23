import 'package:flutter/material.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:mobile/core/device_lock.dart';

void main() {
  testWidgets('locking hides the screen without discarding its progress', (
    tester,
  ) async {
    FlutterSecureStorage.setMockInitialValues({'biometric_enabled': 'true'});
    await tester.pumpWidget(
      MaterialApp(
        home: DeviceLock(
          onClear: () {},
          child: const Scaffold(body: TextField()),
        ),
      ),
    );
    await tester.enterText(find.byType(TextField), 'half written report');

    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.inactive);
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.hidden);
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.paused);
    await tester.pumpAndSettle();

    expect(find.text('Your workspace is locked.'), findsOneWidget);
    expect(find.text('half written report'), findsNothing);
    expect(
      find.text('half written report', skipOffstage: false),
      findsOneWidget,
    );
  });
}
