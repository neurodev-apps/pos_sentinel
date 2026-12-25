/** @odoo-module */

/**
 * POS Sentinel — Event Queue Service
 *
 * Manages a queue of POS audit events and sends them to the backend
 * in batches via orm.call(). Uses fire-and-forget pattern: errors are
 * caught and logged, never shown to the cashier.
 *
 * The service is exposed via the module-level getSentinel() helper for the
 * POS model patches (which lack env.services) — NOT on window, so the audited
 * cashier cannot forge events from the browser console (PS-CR-09).
 */

import { registry } from "@web/core/registry";

const BATCH_SIZE = 20;
const FLUSH_INTERVAL_MS = 5000;
const TYPING_MS = 2000;
const MAX_QUEUE_SIZE = 500;
const MAX_FLUSH_RETRIES = 3;

// Module-level reference to the running service instance. The POS model patches
// (which lack env.services) read it via getSentinel() instead of a global window
// property, so the audited cashier cannot forge events from the console (PS-CR-09).
let _sentinelInstance = null;

export function getSentinel() {
    return _sentinelInstance;
}

export const sentinelService = {
    dependencies: ["orm"],

    start(env, { orm }) {
        const queue = [];
        let flushTimer = null;
        let isFlushing = false;

        function scheduleFlush() {
            if (flushTimer) {
                return;
            }
            flushTimer = setTimeout(() => {
                flushTimer = null;
                flush();
            }, FLUSH_INTERVAL_MS);
        }

        async function flush() {
            if (isFlushing || queue.length === 0) {
                return;
            }
            isFlushing = true;
            const batch = queue.splice(0, BATCH_SIZE);
            try {
                await orm.call("pos.audit.event", "log_events_batch", [batch]);
            } catch (e) {
                console.warn("[POS Sentinel] Failed to flush events:", e);
                // Re-queue only if we haven't exceeded max size
                if (queue.length + batch.length <= MAX_QUEUE_SIZE) {
                    queue.unshift(...batch);
                }
            } finally {
                isFlushing = false;
                if (queue.length > 0) {
                    scheduleFlush();
                }
            }
        }

        /** The cashier that entered a PIN: not the user that opened the till. */
        function cashierEmployeeId() {
            const pos = env.services.pos;
            return (pos?.config?.module_pos_hr && pos.get_cashier?.()?.id) || false;
        }

        // The keypad applies every digit: a price of 1250 is first 1, then 12 and 125. Only
        // the value it ends with is a change, from the one it had before the first digit.
        const typing = new Map();

        function typingKey(line, field) {
            return `${line.uuid} ${field}`;
        }

        function isTyping(line, field) {
            return typing.has(typingKey(line, field));
        }

        /**
         * Log a change once the cashier stops typing it.
         *
         * @param {Function} toEvent gets the value before the first digit, and returns the
         *  type of the event and its data, or nothing if there is no change to log.
         */
        function whenTyped(line, field, before, toEvent) {
            const key = typingKey(line, field);
            const pending = typing.get(key);
            clearTimeout(pending?.timer);
            typing.set(key, {
                before: pending ? pending.before : before,
                toEvent,
                employeeId: cashierEmployeeId(),
                timer: setTimeout(() => finishTyping(key), TYPING_MS),
            });
        }

        /** Forget what is being typed, and return the value that it had before. */
        function forgetTyping(line, field) {
            const key = typingKey(line, field);
            const pending = typing.get(key);
            clearTimeout(pending?.timer);
            typing.delete(key);
            return pending?.before;
        }

        function finishTyping(...keys) {
            for (const key of keys.length ? keys : [...typing.keys()]) {
                const { before, toEvent, employeeId, timer } = typing.get(key);
                clearTimeout(timer);
                typing.delete(key);
                try {
                    const [eventType, data] = toEvent(before) || [];
                    if (eventType) {
                        enqueue(eventType, { employee_id: employeeId, ...data });
                    }
                } catch (e) {
                    console.warn("[POS Sentinel] typed change error:", e);
                }
            }
        }

        function logEvent(eventType, data) {
            // What was typed before goes first.
            finishTyping();
            enqueue(eventType, data);
        }

        function enqueue(eventType, data = {}) {
            // Drop events if queue is full to prevent memory issues
            if (queue.length >= MAX_QUEUE_SIZE) {
                return;
            }
            const event = {
                event_type: eventType,
                pos_session_id: data.pos_session_id || false,
                pos_order_id: data.pos_order_id || false,
                pos_config_id: data.pos_config_id || false,
                product_id: data.product_id || false,
                employee_id: data.employee_id || cashierEmployeeId(),
                amount: data.amount || 0,
                // Without a connection, the server gets it later than it happened.
                details: { ...data.details, device_time: new Date().toISOString() },
            };
            queue.push(event);

            if (queue.length >= BATCH_SIZE) {
                flush();
            } else {
                scheduleFlush();
            }
        }

        async function flushNow() {
            finishTyping();
            if (flushTimer) {
                clearTimeout(flushTimer);
                flushTimer = null;
            }
            let retries = 0;
            while (queue.length > 0 && retries < MAX_FLUSH_RETRIES) {
                const prevLen = queue.length;
                await flush();
                // If queue didn't shrink, we're stuck — break to avoid infinite loop
                if (queue.length >= prevLen) {
                    retries++;
                } else {
                    retries = 0;
                }
            }
        }

        const service = {
            logEvent,
            isTyping,
            whenTyped,
            forgetTyping,
            finishTyping: () => finishTyping(),
            flushNow,
            getQueueSize: () => queue.length,
        };

        // PS-CR-09: expose via module reference, NOT on window.
        _sentinelInstance = service;

        // Cleanup on navigation away to prevent orphaned timers
        window.addEventListener("beforeunload", () => {
            if (flushTimer) {
                clearTimeout(flushTimer);
                flushTimer = null;
            }
            // PS-MD-05: best-effort flush of queued events before unload.
            try {
                finishTyping();
                flush();
            } catch (e) {
                // fire-and-forget — never block unload
            }
            _sentinelInstance = null;
        });

        return service;
    },
};

registry.category("services").add("pos_sentinel", sentinelService);
