// Copyright 2026 The Chromium Authors
// Use of this source code is governed by a BSD-style license that can be
// found in the LICENSE file.

import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {afterEach, beforeEach, describe, it} from 'node:test';

import {TabControl, TAB_LEASE_MS} from '../../src/utils/tabControl.js';

const ENDPOINT = 'ws://127.0.0.1:9222/devtools/browser/abc-123';

describe('TabControl', () => {
  let root: string;
  let control: TabControl;

  beforeEach(() => {
    root = fs.mkdtempSync(path.join(os.tmpdir(), 'tab-control-'));
    process.env['CHROME_DEVTOOLS_MCP_TAB_STATE_DIR'] = root;
    control = new TabControl(ENDPOINT);
  });

  afterEach(() => {
    delete process.env['CHROME_DEVTOOLS_MCP_TAB_STATE_DIR'];
    fs.rmSync(root, {recursive: true, force: true});
  });

  function writeOwner(pid: number, lastUsed: number) {
    const dir = path.join(root, 'abc-123');
    fs.mkdirSync(dir, {recursive: true});
    fs.writeFileSync(
      path.join(dir, 'T1.json'),
      JSON.stringify({owner: {pid, agentPid: 1, lastUsed}}),
    );
  }

  it('refuses a tab that another live process uses', () => {
    writeOwner(process.ppid, Date.now());
    assert.throws(() => control.requireAccess('T1'), /Another agent/);
    assert.match(control.describe('T1') ?? '', /another agent/);
    control.requireAccess('T2');
  });

  it('takes over a tab with an expired lease', () => {
    writeOwner(process.ppid, Date.now() - TAB_LEASE_MS - 1);
    control.requireAccess('T1');
    assert.equal(control.describe('T1'), undefined);
  });

  it('takes over a tab of a process that exited', () => {
    writeOwner(2 ** 30, Date.now());
    control.requireAccess('T1');
  });

  it('refuses a held tab until it is released', () => {
    control.hold('T1', 'sign in');
    assert.equal(new TabControl(ENDPOINT).isHeld('T1'), true);
    assert.throws(() => control.requireAccess('T1'), /sign in/);
    control.release('T1');
    control.requireAccess('T1');
  });

  it('does not open a tab with damaged state', () => {
    control.hold('T1', 'sign in');
    fs.writeFileSync(path.join(root, 'abc-123', 'T1.json'), '{');
    assert.throws(() => control.requireAccess('T1'));
  });
});
