// Copyright 2026 The Chromium Authors
// Use of this source code is governed by a BSD-style license that can be
// found in the LICENSE file.

import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

import type {Page} from '../third_party/browser.js';
import {zod} from '../third_party/index.js';

/** An agent that has not used a tab for this long no longer owns it. */
export const TAB_LEASE_MS = 15 * 60 * 1000;

const STATE_DIR_MAX_AGE_MS = 14 * 24 * 60 * 60 * 1000;

const holdSchema = zod.object({
  pid: zod.number(),
  reason: zod.string(),
  since: zod.number(),
});

const tabStateSchema = zod.object({
  /** The server process that owns the tab, if any. */
  owner: zod
    .object({
      pid: zod.number(),
      /** The agent that started the server. */
      agentPid: zod.number(),
      lastUsed: zod.number(),
    })
    .optional(),
  /** Set while the user controls the tab. */
  hold: holdSchema.optional(),
});

type TabState = zod.infer<typeof tabStateSchema>;

export function stateRoot(): string {
  return (
    process.env['CHROME_DEVTOOLS_MCP_TAB_STATE_DIR'] ??
    path.join(os.homedir(), '.cache', 'chrome-devtools-mcp', 'tabs')
  );
}

function isAlive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    // EPERM means that the process exists but belongs to another user.
    return error instanceof Error && 'code' in error && error.code === 'EPERM';
  }
}

export function targetIdOf(page: Page): string {
  const target = page.target();
  if ('_targetId' in target && typeof target._targetId === 'string') {
    return target._targetId;
  }
  throw new Error('The page has no target id.');
}

/**
 * Records which agent owns a tab and whether the user holds it. The state is
 * on disk, so that several servers connected to one browser, and
 * skills/api-reverse-engineering/scripts/cdp_toolkit.py, see the same state.
 * Page ids differ between servers, so tabs are identified by CDP target id.
 */
export class TabControl {
  readonly #dir: string;

  constructor(wsEndpoint: string) {
    // The last path segment changes with every browser launch. A browser
    // connected over a pipe has no endpoint and is private to this process.
    const browserId =
      /\/devtools\/browser\/([\w-]+)/.exec(wsEndpoint)?.[1] ??
      `local-${process.pid}`;
    this.#dir = path.join(stateRoot(), browserId);
  }

  static forPage(page: Page): TabControl {
    return new TabControl(page.browser().wsEndpoint());
  }

  #file(targetId: string): string {
    return path.join(this.#dir, `${path.basename(targetId)}.json`);
  }

  #read(targetId: string): TabState {
    let text: string;
    try {
      text = fs.readFileSync(this.#file(targetId), 'utf8');
    } catch (error) {
      if (error instanceof Error && 'code' in error && error.code === 'ENOENT') {
        return {};
      }
      throw error;
    }
    // A damaged file must not silently hand a held tab back to agents.
    return tabStateSchema.parse(JSON.parse(text));
  }

  #write(targetId: string, state: TabState): void {
    if (!fs.existsSync(this.#dir)) {
      fs.mkdirSync(this.#dir, {recursive: true, mode: 0o700});
      this.#removeOldBrowsers();
    }
    const file = this.#file(targetId);
    const temporary = `${file}.${process.pid}.tmp`;
    fs.writeFileSync(temporary, JSON.stringify(state), {mode: 0o600});
    fs.renameSync(temporary, file);
  }

  #removeOldBrowsers(): void {
    const root = path.dirname(this.#dir);
    for (const name of fs.readdirSync(root)) {
      const dir = path.join(root, name);
      try {
        if (Date.now() - fs.statSync(dir).mtimeMs > STATE_DIR_MAX_AGE_MS) {
          fs.rmSync(dir, {recursive: true, force: true});
        }
      } catch {
        // Another server removed it first.
      }
    }
  }

  #otherOwner(state: TabState): TabState['owner'] {
    const {owner} = state;
    if (
      !owner ||
      owner.pid === process.pid ||
      Date.now() - owner.lastUsed > TAB_LEASE_MS ||
      !isAlive(owner.pid)
    ) {
      return undefined;
    }
    return owner;
  }

  /** Throws if another agent owns the tab, otherwise makes this one the owner. */
  claim(targetId: string): void {
    const state = this.#read(targetId);
    const other = this.#otherOwner(state);
    if (other) {
      throw new Error(
        `Another agent (process ${other.pid}) is using this tab. Open your own with new_page.`,
      );
    }
    this.#write(targetId, {
      ...state,
      owner: {
        pid: process.pid,
        agentPid: process.ppid,
        lastUsed: Date.now(),
      },
    });
  }

  /** Throws unless this agent may read and control the tab. */
  requireAccess(targetId: string): void {
    const {hold} = this.#read(targetId);
    if (hold) {
      throw new Error(
        `The user has control of this tab (${hold.reason}). Call wait_for_user and do not work around it. If the "Give back" button is missing, call hand_off_to_user to show it again.`,
      );
    }
    this.claim(targetId);
  }

  isHeld(targetId: string): boolean {
    return this.#read(targetId).hold !== undefined;
  }

  hold(targetId: string, reason: string): void {
    this.claim(targetId);
    this.#write(targetId, {
      ...this.#read(targetId),
      hold: {pid: process.pid, reason, since: Date.now()},
    });
  }

  release(targetId: string): void {
    const {owner} = this.#read(targetId);
    this.#write(targetId, {owner});
  }

  /** Removes the state of a closed tab. */
  forget(targetId: string): void {
    fs.rmSync(this.#file(targetId), {force: true});
  }

  /** Describes a tab for list_pages; undefined if the agent can use it. */
  describe(targetId: string): string | undefined {
    const state = this.#read(targetId);
    if (state.hold) {
      return 'controlled by the user';
    }
    const other = this.#otherOwner(state);
    return other ? `in use by another agent (process ${other.pid})` : undefined;
  }
}

/** Pages the user currently holds through a handoff started by this process. */
const heldPages = new WeakSet<Page>();

export function setPageHeld(page: Page, held: boolean): void {
  if (held) {
    heldPages.add(page);
  } else {
    heldPages.delete(page);
  }
}

/**
 * Whether the user controls the page. Nothing the page does meanwhile is
 * recorded, because it can include passwords and one-time codes.
 */
export function isPageHeld(page: Page): boolean {
  return heldPages.has(page);
}
