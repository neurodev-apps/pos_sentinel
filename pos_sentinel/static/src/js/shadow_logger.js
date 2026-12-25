/** @odoo-module */

/**
 * POS Sentinel — Shadow Logger (Odoo 17)
 *
 * Patches POS models (Order, Orderline) and components (PosStore, Navbar,
 * PaymentScreen) to silently capture fraud-relevant events.
 *
 * Odoo 17 naming conventions:
 * - Order and Orderline come from @point_of_sale/app/store/models
 * - Methods: removeOrderline, but remove_paymentline, set_quantity, set_unit_price
 *   and set_discount
 * - A line has order, product, quantity and price
 * - PosStore.removeOrder takes one order, also when it is finished or synchronized
 * - The closing popup is opened by Navbar.closeSession, and PosStore.closePos goes
 *   back to the back office
 *
 * POS models use the module-level getSentinel() from sentinel_service.js (PS-CR-09).
 * POS components use this.env.services.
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
import { Order, Orderline } from "@point_of_sale/app/store/models";
import { PosStore } from "@point_of_sale/app/store/pos_store";
import { Navbar } from "@point_of_sale/app/navbar/navbar";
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
        const order = obj.order || obj;
        return {
            pos_session_id: order.pos_session_id || false,
            pos_config_id: order.pos?.config?.id ?? false,
        };
    } catch {
        return { pos_session_id: false, pos_config_id: false };
    }
}

/**
 * Quantity that leaves the order with a voided line. With the keypad, a line goes
 * through zero before it is removed.
 */
function voidedQty(line, s) {
    const typedOver = s.forgetTyping(line, "qty");
    return typedOver > line.quantity ? typedOver : line.quantity || line.sentinelQty || 0;
}

// ─── Order patches ───────────────────────────────────────────────
patch(Order.prototype, {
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
                    pos_order_id: this.server_id || false,
                    product_id: line.product?.id || false,
                    amount: components.reduce(
                        (sum, l) => sum + (l.price || 0) * voidedQty(l, s),
                        (line.price || 0) * qty
                    ),
                    details: {
                        product_name: line.get_full_product_name?.() || "",
                        qty,
                        price_unit: line.price || 0,
                        discount: line.discount || 0,
                        order_name: this.name || "",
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
                    pos_order_id: this.server_id || false,
                    amount: line.amount || 0,
                    details: {
                        action: "remove_payment",
                        payment_method: line.payment_method?.name || "",
                        amount: line.amount || 0,
                        order_name: this.name || "",
                    },
                });
            } catch (e) {
                console.warn("[POS Sentinel] payment_change error:", e);
            }
        }
        return super.remove_paymentline(...arguments);
    },
});

// ─── Orderline patches ───────────────────────────────────────────
patch(Orderline.prototype, {
    /**
     * Capture: quantity reductions and negative quantities. Adding units is how a
     * product is sold.
     */
    set_quantity(quantity, keep_price) {
        const oldQty = this.quantity;
        const result = super.set_quantity(...arguments);
        const s = sentinel();

        if (s && (this.quantity < oldQty || s.isTyping(this, "qty"))) {
            const { quantity: qty, price: price_unit } = this;
            s.whenTyped(this, "qty", oldQty, (before) => {
                if (!qty) {
                    this.sentinelQty = before;
                }
                if (qty < before) {
                    return [qty < 0 ? "negative_qty" : "line_qty_change", {
                        ...ctx(this),
                        pos_order_id: this.order?.server_id || false,
                        product_id: this.product?.id || false,
                        // What leaves the order, or what is given back.
                        amount: (price_unit || 0) * (qty < 0 ? qty : before - qty),
                        details: {
                            product_name: this.get_full_product_name?.() || "",
                            old_qty: before,
                            new_qty: qty,
                            price_unit: price_unit || 0,
                            order_name: this.order?.name || "",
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
        const oldPrice = this.price;
        super.set_unit_price(...arguments);
        const s = sentinel();

        if (s && this.price_type === "manual" && oldPrice !== undefined && oldPrice !== this.price) {
            const { quantity: qty, price: price_unit, price_type } = this;
            s.whenTyped(this, "price", oldPrice, (before) => {
                if (Math.abs(before - price_unit) > 0.01) {
                    return ["price_override", {
                        ...ctx(this),
                        pos_order_id: this.order?.server_id || false,
                        product_id: this.product?.id || false,
                        amount: price_unit || 0,
                        details: {
                            product_name: this.get_full_product_name?.() || "",
                            old_price: before,
                            new_price: price_unit,
                            qty: qty || 0,
                            price_type,
                            order_name: this.order?.name || "",
                        },
                    }];
                }
            });
        }
    },

    /**
     * Capture: discount changes. An order that is read again gets its discounts with
     * this method too: those lines did not have any before.
     */
    set_discount(discount) {
        const oldDiscount = this.discount;
        super.set_discount(...arguments);
        const s = sentinel();

        if (s && oldDiscount !== undefined && oldDiscount !== this.discount && (this.discount > 0 || s.isTyping(this, "discount"))) {
            const { quantity: qty, price: price_unit, discount: newDiscount } = this;
            s.whenTyped(this, "discount", oldDiscount || 0, (before) => {
                if (newDiscount > 0 && newDiscount !== before) {
                    return ["discount", {
                        ...ctx(this),
                        pos_order_id: this.order?.server_id || false,
                        product_id: this.product?.id || false,
                        amount: (price_unit || 0) * (qty || 0) * (newDiscount / 100),
                        details: {
                            product_name: this.get_full_product_name?.() || "",
                            old_discount: before,
                            new_discount: newDiscount,
                            price_unit: price_unit || 0,
                            qty: qty || 0,
                            order_name: this.order?.name || "",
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
     * Capture: order deletion. This is also how the POS puts away the orders that are
     * paid, and the ones that it reads again from the server or sends to another table.
     */
    removeOrder(order, removeFromServer = true) {
        const s = this.env?.services?.pos_sentinel || sentinel();
        if (s && removeFromServer && order && !order.finalized) {
            try {
                const lineCount = order.get_orderlines().length;
                if (lineCount) {
                    s.logEvent("order_delete", {
                        ...ctx(order),
                        pos_order_id: order.server_id || false,
                        amount: order.get_total_with_tax?.() || 0,
                        details: {
                            order_name: order.name || "",
                            line_count: lineCount,
                            state: order.state || "draft",
                            // PS-CR-10: do not capture customer PII (partner name)
                            // in the immutable cashier-fraud log.
                        },
                    });
                }
            } catch (e) {
                console.warn("[POS Sentinel] order_delete error:", e);
            }
        }
        return super.removeOrder(...arguments);
    },

    /** Send what is pending before going back to the back office. */
    async closePos() {
        await sentinelFlush(this.env);
        return await super.closePos(...arguments);
    },
});

/** The server records the closing of the session itself, when it is done. */
async function sentinelFlush(env) {
    try {
        await (env?.services?.pos_sentinel || sentinel())?.flushNow();
    } catch (e) {
        console.warn("[POS Sentinel] flush error:", e);
    }
}

// ─── Navbar patches (has env.services) ───────────────────────────
patch(Navbar.prototype, {
    /** Send what is pending before the closing popup opens. */
    async closeSession() {
        await sentinelFlush(this.env);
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
        // An order that the server rejected can be edited again.
        if (s && order?.finalized) {
            try {
                const isRefund = order._isRefundOrder?.() || false;
                s.logEvent(isRefund ? "refund" : "order_complete", {
                    ...ctx(order),
                    pos_order_id: order.server_id || false,
                    amount: order.get_total_with_tax?.() || 0,
                    details: {
                        order_name: order.name || "",
                        line_count: order.get_orderlines?.()?.length || 0,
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
