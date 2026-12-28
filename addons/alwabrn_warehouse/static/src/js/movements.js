/** @odoo-module **/
import { Component, onWillStart, useState } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";

const EMPTY = { date_from: "", date_to: "", material: "", work_order: "" };
const PAGE = 100;
const KINDS = [
    ["", "كل الحركات"], ["receipt", "استلام"], ["issue", "صرف"], ["ret", "إرجاع للمستودع"],
    ["to_sec", "مرتجع للكهرباء"], ["open", "رصيد افتتاحي"], ["other", "تسويات وأخرى"],
];

export class AlwMovements extends Component {
    static template = "alwabrn_warehouse.Movements";
    static props = ["*"];
    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.notification = useService("notification");
        this.kinds = KINDS;
        this.footer = "Project Manager | Eng. Ahmed Zahran";
        this.state = useState({ f: { ...EMPTY }, kind: "", limit: PAGE, tab: "balances", data: null, busy: false });
        onWillStart(() => this.load());
    }
    async load() {
        this.state.busy = true;
        try {
            const data = await this.orm.call("alwabrn.movements", "get_data",
                [{ ...this.state.f, kind: this.state.kind, limit: this.state.limit }]);
            this.state.data = data;
            this.state.f.date_from = data.date_from;
            this.state.f.date_to = data.date_to;
        } finally {
            this.state.busy = false;
        }
    }
    apply() {
        const { date_from, date_to } = this.state.f;
        if (date_from && date_to && date_from > date_to) {
            this.notification.add("تاريخ البداية بعد تاريخ النهاية.", { type: "warning" });
            return;
        }
        this.state.limit = PAGE;
        return this.load();
    }
    onKey(ev) {
        if (ev.key === "Enter") this.apply();
    }
    reset() {
        Object.assign(this.state, { f: { ...EMPTY }, kind: "", tab: "balances" });
        return this.apply();
    }
    setKind(kind) {
        this.state.kind = kind;
        return this.apply();
    }
    showMoves(row) {
        Object.assign(this.state, { tab: "moves", kind: "" });
        this.state.f.material = row.sec || row.name;
        return this.apply();
    }
    more() {
        this.state.limit += PAGE;
        return this.load();
    }
    openTx(move) {
        if (!move.tx_id) return;
        this.action.doAction({ type: "ir.actions.act_window", res_model: "alwabrn.transaction",
            res_id: move.tx_id, views: [[false, "form"]] });
    }
    openPending() {
        this.action.doAction("alwabrn_warehouse.action_tx_pending");
    }
    /** The one material on screen, shown as a written-out balance equation. */
    get single() {
        const rows = this.state.data.materials;
        return rows.length === 1 && !this.state.data.work_order ? rows[0] : null;
    }
    fmt(v) {
        return Number(v || 0).toLocaleString("en-US", { maximumFractionDigits: 3 });
    }
    signed(v) {
        return (v > 0 ? "+" : v < 0 ? "−" : "") + this.fmt(Math.abs(v));
    }
}
registry.category("actions").add("alwabrn_movements", AlwMovements);
