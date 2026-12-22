// Copyright 2026 The Chromium Authors
// Use of this source code is governed by a BSD-style license that can be
// found in the LICENSE file.

import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {afterEach, beforeEach, describe, it} from 'node:test';

import {
  assertNotRejected,
  REJECTED_LOGIN_MS,
  rememberRejectedLogin,
} from '../../src/utils/rejectedLogins.js';

describe('rejectedLogins', () => {
  const item = {id: 'i1', version: 3, title: 'T', urls: [], fields: []};
  let root: string;
  let file: string;

  beforeEach(() => {
    root = fs.mkdtempSync(path.join(os.tmpdir(), 'rejected-logins-'));
    file = path.join(root, 'rejected-logins.json');
    process.env['CHROME_DEVTOOLS_MCP_TAB_STATE_DIR'] = root;
  });

  afterEach(() => {
    delete process.env['CHROME_DEVTOOLS_MCP_TAB_STATE_DIR'];
    fs.rmSync(root, {recursive: true, force: true});
  });

  it('refuses a rejected password on the same site only', () => {
    assertNotRejected(item, 'example.com');
    rememberRejectedLogin(item, 'example.com');
    assert.throws(
      () => assertNotRejected(item, 'example.com'),
      /already rejected.*30 more minutes/,
    );
    assertNotRejected(item, 'example.org');
    assertNotRejected({...item, id: 'i2'}, 'example.com');
  });

  it('allows a new attempt after the item was edited', () => {
    rememberRejectedLogin(item, 'example.com');
    assertNotRejected({...item, version: 4}, 'example.com');
  });

  it('allows a new attempt after some time', () => {
    fs.writeFileSync(
      file,
      JSON.stringify({'i1:3@example.com': Date.now() - REJECTED_LOGIN_MS}),
    );
    assertNotRejected(item, 'example.com');
  });

  it('keeps other entries and survives a damaged file', () => {
    fs.writeFileSync(file, '{');
    rememberRejectedLogin(item, 'example.com');
    rememberRejectedLogin(item, 'example.org');
    assert.throws(() => assertNotRejected(item, 'example.com'));
    assert.equal(fs.statSync(file).mode & 0o777, 0o600);
  });
});
