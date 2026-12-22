// Copyright 2026 The Chromium Authors
// Use of this source code is governed by a BSD-style license that can be
// found in the LICENSE file.

import fs from 'node:fs';
import path from 'node:path';

import {zod} from '../third_party/index.js';

import type {OnePasswordItem} from './onePassword.js';
import {stateRoot} from './tabControl.js';

export const REJECTED_LOGIN_MS = 30 * 60_000;

const rejectedLoginsSchema = zod.record(zod.string(), zod.number());

function stateFile(): string {
  return path.join(stateRoot(), 'rejected-logins.json');
}

/** Editing an item in 1Password changes its version, and so its key. */
function loginKey(item: OnePasswordItem, site: string): string {
  return `${item.id ?? item.title}:${item.version ?? 0}@${site}`;
}

function read(): Record<string, number> {
  let entries: Record<string, number>;
  try {
    entries = rejectedLoginsSchema.parse(
      JSON.parse(fs.readFileSync(stateFile(), 'utf8')),
    );
  } catch {
    // Missing or damaged.
    return {};
  }
  return Object.fromEntries(
    Object.entries(entries).filter(
      ([, time]) => Date.now() - time < REJECTED_LOGIN_MS,
    ),
  );
}

/**
 * Remembers, for all servers of this user, that a website rejected the password
 * of an item. Holds no secrets.
 */
export function rememberRejectedLogin(
  item: OnePasswordItem,
  site: string,
): void {
  const file = stateFile();
  fs.mkdirSync(path.dirname(file), {recursive: true, mode: 0o700});
  const temporary = `${file}.${process.pid}.tmp`;
  fs.writeFileSync(
    temporary,
    JSON.stringify({...read(), [loginKey(item, site)]: Date.now()}),
    {mode: 0o600},
  );
  fs.renameSync(temporary, file);
}

/** Throws if the website rejected the password of the item a short time ago. */
export function assertNotRejected(item: OnePasswordItem, site: string): void {
  const time = read()[loginKey(item, site)];
  if (time === undefined) {
    return;
  }
  const minutes = Math.ceil((time + REJECTED_LOGIN_MS - Date.now()) / 60_000);
  throw new Error(
    `${site} already rejected the password of "${item.title}". Nothing was filled in, because another attempt could lock the account. Ask the user to correct the item in 1Password or to sign in themselves. Without a change to the item, this is refused for ${minutes} more minutes.`,
  );
}
