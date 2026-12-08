import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:trackway_app/screens/login/driver_register.dart';

void main() {
  Future<void> pumpForm(WidgetTester tester) async {
    tester.view.physicalSize = const Size(1080, 2400);
    tester.view.devicePixelRatio = 2.0;
    addTearDown(tester.view.reset);
    await tester.pumpWidget(const MaterialApp(home: DriverRegister()));
  }

  testWidgets('empty form shows validation messages', (tester) async {
    await pumpForm(tester);
    await tester.ensureVisible(find.text('Create Account'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Create Account'));
    await tester.pump();

    expect(find.text('Choose a username'), findsOneWidget);
    expect(find.text('Use at least 8 characters'), findsOneWidget);
    expect(find.text('Enter the driver code'), findsOneWidget);
  });

  testWidgets('mismatched passwords and bad username are caught', (tester) async {
    await pumpForm(tester);
    final fields = find.byType(TextFormField);
    await tester.enterText(fields.at(1), 'a b');
    await tester.enterText(fields.at(3), 'Bus-Route-4471');
    await tester.enterText(fields.at(4), 'Bus-Route-9999');
    await tester.ensureVisible(find.text('Create Account'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Create Account'));
    await tester.pump();

    expect(find.text('3-30 letters or numbers (_ . - allowed, no spaces)'), findsOneWidget);
    expect(find.text('Passwords do not match'), findsOneWidget);
  });
}
