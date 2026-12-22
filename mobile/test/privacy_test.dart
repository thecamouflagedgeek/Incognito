import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:mobile/privacy/detector.dart';
import 'package:mobile/privacy/review.dart';

void main() {
  test('OCR excerpts mask sensitive content and retain a review warning', () {
    final findings = inspectText(
      'Contact jane@example.org or 9876543210.',
      ocr: true,
    );
    expect(
      findings,
      containsAll(['OCR: Email', 'OCR: Phone or personal number']),
    );
    expect(findings.join(), contains('Contact [redacted] or [redacted].'));
    expect(findings.join(), isNot(contains('jane')));
    expect(findings.join(), isNot(contains('9876543210')));
  });

  test('a changed or missing attachment fails preflight', () async {
    final dir = await Directory.systemTemp.createTemp('privacy-check-');
    final file = File('${dir.path}/synthetic.txt');
    addTearDown(() async {
      if (await file.exists()) await file.delete();
      await dir.delete();
    });
    final original = utf8.encode('fixture');
    await file.writeAsBytes(original);
    final digest = evidenceDigest(original);
    expect(await matchesReview(file, digest), isTrue);
    await file.writeAsString('changed');
    expect(await matchesReview(file, digest), isFalse);
    await file.delete();
    expect(await matchesReview(file, digest), isFalse);
  });

  test('PII and contextual clues are masked without changing the draft', () {
    const draft =
        'My name is Jane Doe. Email jane@example.org, +91 98765 43210. '
        'Employee ID: AB1234. I am the only analyst in Lisbon. Room 302. 09:15.';
    final result = PrivacyScan(draft);
    expect(
      result.labels,
      containsAll([
        'Possible name',
        'Email',
        'Phone or personal number',
        'Employee or student ID',
        'Unique role or small group',
        'Workplace or location',
        'Exact time or date',
      ]),
    );
    for (final part in [
      'Jane',
      '98765',
      'example.org',
      'AB1234',
      'Lisbon',
      '302',
      '09:15',
    ]) {
      expect(result.redacted, isNot(contains(part)));
    }
    expect(PrivacyScan(result.redacted).labels, isEmpty);
    expect(result.source, draft);
    expect(PrivacyScan('  Keep my words.\n').redacted, '  Keep my words.\n');
  });

  test('location, filename, embedded document properties and text', () {
    expect(PrivacyScan('12.3456, 78.9012').labels, contains('Coordinates'));
    expect(neutralName('Jane_Doe_123.JPG', 0), 'attachment-1.jpg');
    expect(() => neutralName('private/name', 0), throwsFormatException);
    expect(
      inspectContent(utf8.encode('a@b.com'), 'text/plain'),
      contains('Email'),
    );
    expect(
      inspectContent(
        utf8.encode('%PDF-1.4 /Author /Encrypt'),
        'application/pdf',
      ).join(),
      contains('author'),
    );
    expect(
      inspectContent(
        utf8.encode('PK docProps/core.xml'),
        'application/docx',
      ).join(),
      contains('last editor'),
    );
  });

  test('EXIF GPS pointer, malformed data and immutable original bytes', () {
    final image = Uint8List.fromList([
      255,
      216,
      255,
      ...ascii.encode('Exif'),
      0,
      0,
      73,
      73,
      42,
      0,
      8,
      0,
      0,
      0,
      1,
      0,
      37,
      136,
      4,
      0,
      1,
      0,
      0,
      0,
      26,
      0,
      0,
      0,
    ]);
    final digest = evidenceDigest(image);
    expect(inspectContent(image, 'image/jpeg'), contains('GPS location'));
    expect(evidenceDigest(image), digest);
    image[13] = 255;
    expect(evidenceDigest(image), isNot(digest));
    expect(
      inspectContent(image, 'image/jpeg'),
      isNot(contains('GPS location')),
    );
  });

  testWidgets('review returns the re-scanned preview, never silent changes', (
    tester,
  ) async {
    Review? result;
    await tester.pumpWidget(
      MaterialApp(
        home: Builder(
          builder: (context) => TextButton(
            onPressed: () async {
              result = await reviewPrivacy(
                context,
                text: 'Write to a@b.com.',
                demo: false,
                files: [],
              );
            },
            child: const Text('Review'),
          ),
        ),
      ),
    );
    await tester.tap(find.text('Review'));
    await tester.pumpAndSettle();
    expect(find.text('Redacted preview · re-scanned'), findsOneWidget);
    expect(result, isNull);
    await tester.tap(find.text('Submit reviewed report'));
    await tester.pumpAndSettle();
    expect(result?.text, 'Write to [redacted].');
  });

  testWidgets('unreadable attachment blocks submission', (tester) async {
    await tester.pumpWidget(
      MaterialApp(
        home: Builder(
          builder: (context) => TextButton(
            onPressed: () => reviewPrivacy(
              context,
              text: 'Report',
              demo: false,
              files: [(name: 'x.pdf', path: null)],
            ),
            child: const Text('Review'),
          ),
        ),
      ),
    );
    await tester.tap(find.text('Review'));
    await tester.pumpAndSettle();
    expect(find.textContaining('Unreadable'), findsOneWidget);
    expect(
      tester.widget<FilledButton>(find.byType(FilledButton)).onPressed,
      isNull,
    );
  });
}
