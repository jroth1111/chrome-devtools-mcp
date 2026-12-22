// Copyright 2026 The Chromium Authors
// Use of this source code is governed by a BSD-style license that can be
// found in the LICENSE file.

import type {ElementHandle} from '../third_party/browser.js';
import {zod} from '../third_party/index.js';
import {
  belongsToSite,
  credentialHost,
  fieldValue,
  getItem,
  listLogins,
  siteOf,
} from '../utils/onePassword.js';
import {isPageHeld, setPageHeld} from '../utils/tabControl.js';

import {ToolCategory} from './categories.js';
import {definePageTool, type PageToolFactory} from './ToolDefinition.js';
import {FILL_FROM_1PASSWORD_TOOL_NAME} from './toolNames.js';

const SETTLE_TIMEOUT_MS = 10_000;

/** Waits until the form is gone. Returns false if the field is still shown. */
async function waitUntilSubmitted(
  field: ElementHandle<Element>,
  signal?: AbortSignal,
): Promise<boolean> {
  const deadline = Date.now() + SETTLE_TIMEOUT_MS;
  while (Date.now() < deadline) {
    signal?.throwIfAborted();
    // Fails once the document of the field is gone.
    const isShown = await field
      .evaluate(element => element.isConnected && element.checkVisibility())
      .catch(() => false);
    if (!isShown) {
      return true;
    }
    await new Promise(resolve => setTimeout(resolve, 200));
  }
  return false;
}

async function clearField(field: ElementHandle<Element>): Promise<void> {
  await field
    .evaluate(element => {
      if (element instanceof HTMLInputElement) {
        element.value = '';
        element.dispatchEvent(new Event('input', {bubbles: true}));
      }
    })
    // The document of the field is gone, and the value with it.
    .catch(() => undefined);
}

export const list1PasswordLogins: PageToolFactory = definePageTool(() => ({
  name: 'list_1password_logins',
  description:
    'Lists the 1Password logins saved for the website of the page: id, title, username and vault. Never returns passwords. The user may have to approve the request in 1Password.',
  annotations: {
    category: ToolCategory.INPUT,
    readOnlyHint: true,
    conditions: ['onePassword'],
  },
  schema: {},
  blockedByDialog: false,
  concurrency: 'page',
  verifyFilesSchema: {},
  handler: async (request, response) => {
    const page = request.page.pptrPage;
    const site = await siteOf(page.browser(), credentialHost(page.url()));
    const logins = (await listLogins(request.signal)).filter(login =>
      belongsToSite(login.urls, site),
    );
    response.appendResponseLine(
      logins.length
        ? `1Password logins for ${site}:`
        : `1Password has no login for ${site}.`,
    );
    for (const login of logins) {
      response.appendResponseLine(
        JSON.stringify({
          id: login.id,
          title: login.title,
          username: login.additional_information,
          vault: login.vault.name,
        }),
      );
    }
  },
}));

export const fillFrom1Password: PageToolFactory = definePageTool(() => ({
  name: FILL_FROM_1PASSWORD_TOOL_NAME,
  description:
    'Fills a username, password or one-time code from 1Password into the page without showing it to you, and submits passwords and codes right away. ' +
    'Use it only to sign in where the user asked you to. ' +
    'Refuses if the website is not one saved in the 1Password item. ' +
    'Requests made meanwhile are not recorded and not blocked by set_write_blocking. ' +
    'The user may have to approve the request in 1Password.',
  annotations: {
    category: ToolCategory.INPUT,
    readOnlyHint: false,
    conditions: ['onePassword'],
  },
  schema: {
    item: zod
      .string()
      .min(1)
      .describe('The id (preferred) or exact title of the 1Password item.'),
    vault: zod
      .string()
      .min(1)
      .optional()
      .describe('The vault, if several items have the same title.'),
    field: zod
      .enum(['username', 'password', 'one-time code'])
      .describe('What to fill in.'),
    uid: zod
      .string()
      .describe('The uid of the input from the page content snapshot.'),
    submitUid: zod
      .string()
      .optional()
      .describe(
        'The uid of the button that submits the form. Without it, passwords and one-time codes are submitted with Enter, and usernames are not submitted.',
      ),
  },
  blockedByDialog: true,
  concurrency: 'exclusive',
  verifyFilesSchema: {},
  handler: async (request, response) => {
    const {item: itemName, vault, field, uid, submitUid} = request.params;
    const page = request.page.pptrPage;
    using input = await request.page.getElementByUid(uid);
    using submit = submitUid
      ? await request.page.getElementByUid(submitUid)
      : undefined;

    const kind = await input.evaluate(element =>
      element instanceof HTMLInputElement
        ? {type: element.type, maxLength: element.maxLength}
        : undefined,
    );
    if (!kind) {
      throw new Error(`Element uid "${uid}" is not an input.`);
    }
    if ((field === 'password') !== (kind.type === 'password')) {
      if (field !== 'one-time code') {
        throw new Error(`Element uid "${uid}" is not a ${field} input.`);
      }
    }

    // The frame decides: a page can embed the form of another website.
    const site = await siteOf(
      page.browser(),
      credentialHost(input.frame.url()),
    );
    const item = await getItem(itemName, vault, request.signal);
    if (!belongsToSite(item.urls, site)) {
      throw new Error(
        `The 1Password item "${item.title}" is not saved for ${site}. Do not work around this; ask the user.`,
      );
    }
    const value = fieldValue(item, field);
    const isSecret = field !== 'username';

    const wasHeld = isPageHeld(page);
    let isSubmitted = true;
    // Keeps the secret out of the recorded requests and console messages.
    setPageHeld(page, true);
    try {
      const result = await request.page.waitForEventsAfterAction(
        async signal => {
          if (kind.maxLength === 1) {
            // One input per digit: the page moves the focus while typing.
            await input.focus();
            await page.keyboard.type(value);
          } else {
            await input.asLocator().fill(value, {signal});
          }
          if (submit) {
            // Some forms submit by themselves after the last digit.
            await submit
              .asLocator()
              .setTimeout(5000)
              .click({signal})
              .catch((error: unknown) => {
                if (!isSecret) {
                  throw error;
                }
              });
          } else if (isSecret) {
            await input.press('Enter').catch(() => undefined);
          }
        },
      );
      if (isSecret) {
        isSubmitted = await waitUntilSubmitted(input, request.signal);
      }
      response.attachWaitForResult(result);
    } finally {
      if (isSecret) {
        await clearField(input);
      }
      setPageHeld(page, wasHeld);
    }
    response.appendResponseLine(
      isSubmitted
        ? `Filled the ${field} from "${item.title}". Take a new snapshot to see the result.`
        : `Filled and submitted the ${field} from "${item.title}", but the form is still shown, so the website may have rejected it. The field was cleared. Do not retry more than once, because accounts can get locked.`,
    );
  },
}));
