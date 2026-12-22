// Copyright 2026 The Chromium Authors
// Use of this source code is governed by a BSD-style license that can be
// found in the LICENSE file.

import assert from 'node:assert/strict';
import {describe, it} from 'node:test';

import {WriteBlocker} from '../../src/utils/writeBlocking.js';

const url = 'https://example.com/api';

describe('WriteBlocker', () => {
  const graphql = (query: string) => JSON.stringify({query});
  const cases: Array<[string, string, string | undefined, boolean]> = [
    ['GET', 'GET', undefined, false],
    ['HEAD', 'HEAD', undefined, false],
    ['POST without body', 'POST', undefined, true],
    ['DELETE', 'DELETE', undefined, true],
    ['form POST', 'POST', 'a=1', true],
    ['GraphQL query', 'POST', graphql('query A { a }'), false],
    ['GraphQL shorthand', 'POST', graphql('{ a }'), false],
    ['GraphQL after comment', 'POST', graphql('# hi\nquery A { a }'), false],
    ['GraphQL mutation', 'POST', graphql('mutation A { a }'), true],
    [
      'mutation next to a query',
      'POST',
      graphql('query A { a } mutation B { b }'),
      true,
    ],
    ['persisted query', 'POST', '{"extensions":{}}', true],
    ['search text named query', 'POST', '{"query":"shoes"}', true],
    [
      'batch with a mutation',
      'POST',
      '[{"query":"{ a }"},{"query":"mutation { b }"}]',
      true,
    ],
    ['empty batch', 'POST', '[]', true],
  ];
  for (const [name, method, body, expected] of cases) {
    it(`${expected ? 'blocks' : 'allows'} ${name}`, () => {
      const blocker = new WriteBlocker();
      assert.equal(blocker.shouldBlock({url, method, body}), expected);
      assert.equal(blocker.blocked, expected ? 1 : 0);
    });
  }

  it('allows listed URLs only', () => {
    const blocker = new WriteBlocker(['https://example.com/api/search*']);
    assert.equal(
      blocker.shouldBlock({url: `${url}/search?q=1`, method: 'POST'}),
      false,
    );
    assert.equal(
      blocker.shouldBlock({url: `${url}/save`, method: 'POST'}),
      true,
    );
  });
});
