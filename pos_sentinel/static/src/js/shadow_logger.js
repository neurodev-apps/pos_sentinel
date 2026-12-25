/** @odoo-module */

/**
 * POS Sentinel — Shadow Logger (Odoo 18)
 *
 * Patches POS models (PosOrder, PosOrderline) and components (PosStore,
 * PaymentScreen) to silently capture fraud-relevant events.
 *
 * Odoo 18 mixes both ways of naming: removeOrderline and deleteOrders, but
 * remove_paymentline, set_quantity, set_unit_price and set_discount.
 *
 * POS models (PosOrder, PosOrderline) don't have access to env.services,
 * so we use the module-level getSentinel() from sentinel_service.js (PS-CR-09).
 * POS components (PosStore, PaymentScreen) use this.env.services.
 *
 * The server records what goes through it: cash movements and the opening and
 * closing of the session.
 *
 * Design principles:
 * - Fire-and-forget: errors never block the POS UI
 * - Zero overhead: no popups, no delays for the cashier
 * - Captures old/new values for forensic analysis
 * - What the cashier types is logged when it is finished, not digit by digit
 */

import { patch } from "@web/core/utils/patch";
import { PosOrder } from "@point_of_sale/app/models/pos_order";
import { PosOrderline } from "@point_of_sale/app/models/pos_order_line";
import { PosStore } from "@point_of_sale/app/store/pos_store";
import { PaymentScreen } from "@point_of_sale/app/screens/payment_screen/payment_screen";
import { getSentinel } from "./sentinel_service";

// ─── Helpers ─────────────────────────────────────────────────────

/** Get the sentinel service via module reference, not window (PS-CR-09). */
function sentinel() {
    return getSentinel();
}

/** Extract POS context from a model instance (order or orderline) */
function ctx(obj) {
    try {
        // PosOrderline has order_id, not session/config directly
        const order = obj.order_id || obj;
        return {
            pos_session_id: order.session?.id ?? false,
            pos_config_id: order.config?.id ?? false,
        };
    } catch {
        return { pos_session_id: false, pos_config_id: false };
    }
}

/** Name of the order. Until it is saved, only the number of its receipt. */
function orderName(order) {
    return (order?.name !== "/" && order?.name) || order?.pos_reference || "";
}

/**
 * Quantity that leaves the order with a voided line. With the keypad, a line goes
 * through zero before it is removed.
 */
function voidedQty(line, s) {
    const typedOver = s.forgetTyping(line, "qty");
    return typedOver > line.qty ? typedOver : line.qty || line.uiState?.sentinelQty || 0;
}

// ─── PosOrder patches ────────────────────────────────────────────
patch(PosOrder.prototype, {
    /**
     * Capture: line removal (void)
     */
    removeOrderline(line) {
        const s = sentinel();
        if (s && line) {
            try {
                // The price of a combo is in its components, removed along with it.
                const qty = voidedQty(line, s);
                const components = (line.getAllLinesInCombo?.() || []).filter((l) => l !== line);
                s.logEvent("void_line", {
                    ...ctx(this),
                    pos_order_id: this.id || false,
                    product_id: line.product_id?.id || false,
                    amount: components.reduce(
                        (sum, l) => sum + (l.price_unit || 0) * voidedQty(l, s),
                        (line.price_unit || 0) * qty
                    ),
                    details: {
                        product_name: line.get_full_product_name?.() || "",
                        qty,
                        price_unit: line.price_unit || 0,
                        discount: line.discount || 0,
                        order_name: orderName(this),
                    },
                });
            } catch (e) {
                console.warn("[POS Sentinel] void_line error:", e);
            }
        }
        return super.removeOrderline(...arguments);
    },

    /**
     * Capture: payment line removal. Adding one is how every sale is paid, and the
     * lines without an amount are discarded by the POS itself.
     */
    remove_paymentline(line) {
        const s = sentinel();
        if (s && line?.amount) {
            try {
                s.logEvent("payment_change", {
                    ...ctx(this),
                    pos_order_id: this.id || false,
                    amount: line.amount || 0,
                    details: {
                        action: "remove_payment",
                        payment_method: line.payment_method_id?.name || "",
                        amount: line.amount || 0,
                        order_name: orderName(this),
                    },
                });
            } catch (e) {
                console.warn("[POS Sentinel] payment_change error:", e);
            }
        }
        return super.remove_paymentline(...arguments);
    },
});

// ─── PosOrderline patches ────────────────────────────────────────
patch(PosOrderline.prototype, {
    /**
     * Capture: quantity reductions and negative quantities. Adding units is how a
     * product is sold.
     */
    set_quantity(quantity, keep_price) {
        const oldQty = this.qty;
        const result = super.set_quantity(...arguments);
        const s = sentinel();

        if (s && (this.qty < oldQty || s.isTyping(this, "qty"))) {
            const { qty, price_unit } = this;
            s.whenTyped(this, "qty", oldQty, (before) => {
                if (!qty && this.uiState) {
                    this.uiState.sentinelQty = before;
                }
                if (qty < before) {
                    return [qty < 0 ? "negative_qty" : "line_qty_change", {
                        ...ctx(this),
                        pos_order_id: this.order_id?.id || false,
                        product_id: this.product_id?.id || false,
                        // What leaves the order, or what is given back.
                        amount: (price_unit || 0) * (qty < 0 ? qty : before - qty),
                        details: {
                            product_name: this.get_full_product_name?.() || "",
                            old_qty: before,
                            new_qty: qty,
                            price_unit: price_unit || 0,
                            order_name: orderName(this.order_id),
                        },
                    }];
                }
            });
        }
        return result;
    },

    /**
     * Capture: manual price overrides. The POS also sets prices by itself, with the
     * pricelists and the barcodes that carry a price (labels of a scale): those lines
     * are not marked as manual when it does.
     */
    set_unit_price(price) {
        const oldPrice = this.price_unit;
        super.set_unit_price(...arguments);
        const s = sentinel();

        if (s && this.price_type === "manual" && oldPrice !== undefined && oldPrice !== this.price_unit) {
            const { qty, price_unit, price_type } = this;
            s.whenTyped(this, "price", oldPrice, (before) => {
                if (Math.abs(before - price_unit) > 0.01) {
                    return ["price_override", {
                        ...ctx(this),
                        pos_order_id: this.order_id?.id || false,
                        product_id: this.product_id?.id || false,
                        amount: price_unit || 0,
                        details: {
                            product_name: this.get_full_product_name?.() || "",
                            old_price: before,
                            new_price: price_unit,
                            qty: qty || 0,
                            price_type,
                            order_name: orderName(this.order_id),
                        },
                    }];
                }
            });
        }
    },

    /**
     * Capture: discount changes
     */
    set_discount(discount) {
        const oldDiscount = this.discount;
        super.set_discount(...arguments);
        const s = sentinel();

        if (s && oldDiscount !== this.discount && (this.discount > 0 || s.isTyping(this, "discount"))) {
            const { qty, price_unit, discount: newDiscount } = this;
            s.whenTyped(this, "discount", oldDiscount || 0, (before) => {
                if (newDiscount > 0 && newDiscount !== before) {
                    return ["discount", {
                        ...ctx(this),
                        pos_order_id: this.order_id?.id || false,
                        product_id: this.product_id?.id || false,
                        amount: (price_unit || 0) * (qty || 0) * (newDiscount / 100),
                        details: {
                            product_name: this.get_full_product_name?.() || "",
                            old_discount: before,
                            new_discount: newDiscount,
                            price_unit: price_unit || 0,
                            qty: qty || 0,
                            order_name: orderName(this.order_id),
                        },
                    }];
                }
            });
        }
    },
});

// ─── PosStore patches (has env.services) ─────────────────────────
patch(PosStore.prototype, {
    /**
     * Capture: order deletion (batch), once it is done. An order without lines, such
     * as a table left empty or merged into another one, has nothing to audit.
     */
    async deleteOrders(orders, serverIds = []) {
        const s = this.env?.services?.pos_sentinel || sentinel();
        // The lines are gone when the order is.
        s?.finishTyping();
        const events = [];
        for (const order of (s && orders) || []) {
            try {
                if (order?.lines?.length) {
                    events.push({
                        pos_session_id: this.session?.id ?? false,
                        pos_config_id: this.config?.id ?? false,
                        pos_order_id: order.id || false,
                        amount: order.get_total_with_tax?.() || 0,
                        details: {
                            order_name: orderName(order),
                            line_count: order.lines.length,
                            state: order.state || "",
                            // PS-CR-10: do not capture customer PII (partner name)
                            // in the immutable cashier-fraud log.
                        },
                    });
                }
            } catch (e) {
                console.warn("[POS Sentinel] order_delete error:", e);
            }
        }
        const result = await super.deleteOrders(...arguments);
        if (result !== false) {
            events.forEach((event) => s.logEvent("order_delete", event));
        }
        return result;
    },

    /**
     * Send what is pending before the closing popup opens. The server records the
     * closing itself, when it is done.
     */
    async closeSession() {
        const s = this.env?.services?.pos_sentinel || sentinel();
        try {
            await s?.flushNow();
        } catch (e) {
            console.warn("[POS Sentinel] flush error:", e);
        }
        return await super.closeSession(...arguments);
    },
});

// ─── PaymentScreen patches (has env.services) ────────────────────
patch(PaymentScreen.prototype, {
    async validateOrder(isForceValidate) {
        this.sentinelForced = Boolean(isForceValidate);
        return await super.validateOrder(...arguments);
    },

    /**
     * Capture: order paid / refund, after every check and confirmation. The screen may
     * move on to the next order when it is done.
     */
    async _finalizeValidation() {
        const order = this.currentOrder;
        const wasPaid = order?.finalized;
        try {
            return await super._finalizeValidation(...arguments);
        } finally {
            if (!wasPaid) {
                this.sentinelLogPaid(order);
            }
        }
    },

    sentinelLogPaid(order) {
        const s = this.env?.services?.pos_sentinel || sentinel();
        // An order that the server rejected goes back to draft.
        if (s && order?.finalized) {
            try {
                const isRefund = order._isRefundOrder?.() || false;
                s.logEvent(isRefund ? "refund" : "order_complete", {
                    pos_session_id: order.session?.id ?? false,
                    pos_config_id: order.config?.id ?? false,
                    pos_order_id: order.id || false,
                    amount: order.get_total_with_tax?.() || 0,
                    details: {
                        order_name: orderName(order),
                        line_count: order.lines?.length || 0,
                        total: order.get_total_with_tax?.() || 0,
                        is_refund: isRefund,
                        // PS-CR-10: do not capture customer PII (partner name).
                        force_validate: this.sentinelForced,
                    },
                });
            } catch (e) {
                console.warn("[POS Sentinel] order_complete error:", e);
            }
        }
    },
});
