// Copyright 2026 The Chromium Authors
// Use of this source code is governed by a BSD-style license that can be
// found in the LICENSE file.

import assert from 'node:assert/strict';
import {describe, it} from 'node:test';

import {
  assertCanSubmit,
  belongsToSite,
  credentialHost,
  fieldValue,
  getItem,
} from '../../src/utils/onePassword.js';

describe('onePassword', () => {
  it('matches the websites of an item by site', () => {
    const urls = [{href: 'account.example.com'}, {href: 'http://127.0.0.1:80/'}];
    assert.ok(belongsToSite(urls, 'example.com'));
    assert.ok(belongsToSite(urls, '127.0.0.1'));
    assert.ok(!belongsToSite(urls, 'ample.com'));
    assert.ok(!belongsToSite(urls, 'com'));
    assert.ok(!belongsToSite(urls, 'example.com.evil.test'));
    assert.ok(!belongsToSite([{href: 'https://a.0.0.1/'}, {href: ''}], '0.0.1'));
    assert.ok(!belongsToSite([], 'example.com'));
  });

  it('refuses to submit while write blocking is on', () => {
    assert.throws(() => assertCanSubmit(true), /Nothing was filled/);
    assertCanSubmit(false);
  });

  it('accepts only secure pages', () => {
    assert.equal(credentialHost('https://a.example.com/x'), 'a.example.com');
    assert.equal(credentialHost('http://127.0.0.1:8080/'), '127.0.0.1');
    for (const url of ['http://example.com/', 'about:blank', 'file:///a']) {
      assert.throws(() => credentialHost(url), /only filled on https/);
    }
  });

  it('reads the fields of an item', () => {
    const item = {
      title: 'T',
      urls: [],
      fields: [
        {purpose: 'USERNAME', type: 'STRING', value: 'u'},
        {purpose: 'PASSWORD', type: 'CONCEALED', value: 'p'},
        {type: 'OTP', value: 'otpauth://seed', totp: '123456'},
      ],
    };
    assert.equal(fieldValue(item, 'username'), 'u');
    assert.equal(fieldValue(item, 'password'), 'p');
    assert.equal(fieldValue(item, 'one-time code'), '123456');
    assert.throws(
      () => fieldValue({...item, fields: []}, 'password'),
      /has no password/,
    );
  });

  it('rejects names that look like options', async () => {
    await assert.rejects(getItem('--reveal'), /must not start/);
  });
});
