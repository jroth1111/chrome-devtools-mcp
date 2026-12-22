// Copyright 2026 The Chromium Authors
// Use of this source code is governed by a BSD-style license that can be
// found in the LICENSE file.

import {zod} from '../third_party/index.js';
import {UserHandoff} from '../UserHandoff.js';
import {TabControl, targetIdOf} from '../utils/tabControl.js';

import {ToolCategory} from './categories.js';
import {definePageTool, type PageToolFactory} from './ToolDefinition.js';
import {
  CANCEL_HANDOFF_TOOL_NAME,
  HAND_OFF_TOOL_NAME,
  WAIT_FOR_USER_TOOL_NAME,
} from './toolNames.js';

export const handOffToUser: PageToolFactory = definePageTool(() => ({
  name: HAND_OFF_TOOL_NAME,
  description:
    'Gives the page to the user, for example to sign in, enter a one-time code or solve a CAPTCHA. ' +
    'Never ask for or type the user\'s passwords or codes; use this tool. ' +
    'Shows a bar in the page with a button that gives it back. Until then other tools refuse this page, and its network requests and console messages are not recorded. ' +
    `Returns immediately; call ${WAIT_FOR_USER_TOOL_NAME} next.`,
  annotations: {
    category: ToolCategory.NAVIGATION,
    readOnlyHint: false,
    conditions: ['sharedBrowser'],
  },
  schema: {
    reason: zod
      .string()
      .min(1)
      .max(120)
      .describe(
        'What the user should do, shown in the page. Example: "sign in to Booking.com".',
      ),
  },
  blockedByDialog: false,
  concurrency: 'exclusive',
  verifyFilesSchema: {},
  handler: async (request, response) => {
    await UserHandoff.start(request.page.pptrPage, request.params.reason);
    response.appendResponseLine(
      `The user now has control of the page. Tell them what to do, then call ${WAIT_FOR_USER_TOOL_NAME}.`,
    );
  },
}));

export const waitForUser: PageToolFactory = definePageTool(() => ({
  name: WAIT_FOR_USER_TOOL_NAME,
  description: `Waits until the user gives back a page passed to them with ${HAND_OFF_TOOL_NAME}. Call it again if the user is not done yet.`,
  annotations: {
    category: ToolCategory.NAVIGATION,
    readOnlyHint: true,
    conditions: ['sharedBrowser'],
  },
  schema: {
    timeout: zod
      .number()
      .int()
      .min(1)
      .max(600_000)
      .optional()
      .describe('Maximum time to wait in milliseconds. Default: 50000.'),
  },
  blockedByDialog: false,
  concurrency: 'none',
  verifyFilesSchema: {},
  handler: async (request, response) => {
    const page = request.page.pptrPage;
    const handoff = UserHandoff.get(page);
    if (!handoff) {
      if (TabControl.forPage(page).isHeld(targetIdOf(page))) {
        throw new Error(
          `Another process gave this page to the user. Call ${HAND_OFF_TOOL_NAME} to show the button here.`,
        );
      }
      response.appendResponseLine('The user does not have control of the page.');
      return;
    }
    const outcome = await handoff.wait(
      request.params.timeout ?? 50_000,
      request.signal,
    );
    const messages = {
      returned:
        'The user gave the page back. Take a new snapshot before continuing.',
      stopped:
        'The user pressed "Stop agent" and keeps the page. Stop working on this task and ask them how to proceed.',
      closed: 'The user closed the page.',
      cancelled: 'You took the page back.',
      pending: `The user still has control. Call ${WAIT_FOR_USER_TOOL_NAME} again to keep waiting.`,
    };
    response.appendResponseLine(messages[outcome]);
  },
}));

export const cancelHandoff: PageToolFactory = definePageTool(() => ({
  name: CANCEL_HANDOFF_TOOL_NAME,
  description: `Takes back a page passed to the user with ${HAND_OFF_TOOL_NAME}. Use it only if the user tells you to continue yourself. Refused once the user has clicked or typed in the page.`,
  annotations: {
    category: ToolCategory.NAVIGATION,
    readOnlyHint: false,
    conditions: ['sharedBrowser'],
  },
  schema: {},
  blockedByDialog: false,
  concurrency: 'none',
  verifyFilesSchema: {},
  handler: async (request, response) => {
    const page = request.page.pptrPage;
    const handoff = UserHandoff.get(page);
    if (handoff?.isActive) {
      await handoff.cancel();
      response.appendResponseLine('You have control of the page again.');
      return;
    }
    if (TabControl.forPage(page).isHeld(targetIdOf(page))) {
      throw new Error(
        'Another process gave this page to the user. Only the user can give it back.',
      );
    }
    response.appendResponseLine('The user does not have control of the page.');
  },
}));

export const setWriteBlocking: PageToolFactory = definePageTool(() => ({
  name: 'set_write_blocking',
  description:
    'Blocks requests of the page that could change data, so that you can explore a live app safely. ' +
    'Blocks every method except GET, HEAD and OPTIONS, but lets GraphQL queries sent as POST through. ' +
    'Blocked requests fail in the page and stay readable with get_network_request, including their body. ' +
    'Does not cover WebSocket messages, GET requests with side effects, or other pages, including popups. ' +
    'Turn it off only to sign in, or if the user agreed to the change you are about to make.',
  annotations: {
    category: ToolCategory.NETWORK,
    readOnlyHint: false,
    conditions: ['sharedBrowser'],
  },
  schema: {
    enabled: zod.boolean().describe('Whether to block writes.'),
    allow: zod
      .array(zod.string())
      .optional()
      .describe(
        'URL patterns that are never blocked, for endpoints that only read data but use POST. Example: "https://example.com/api/search*". Replaces the previous list.',
      ),
  },
  blockedByDialog: false,
  concurrency: 'page',
  verifyFilesSchema: {},
  handler: async (request, response) => {
    const {enabled, allow} = request.params;
    const blocked = await request.page.setWriteBlocking(enabled, allow);
    response.appendResponseLine(
      enabled
        ? 'Writes from this page are blocked.'
        : `Writes from this page are allowed. ${blocked} request(s) were blocked.`,
    );
  },
}));
