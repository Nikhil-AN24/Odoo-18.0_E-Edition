import { Component, onWillStart } from "@odoo/owl";
import { browser } from "@web/core/browser/browser";
import { _t } from "@web/core/l10n/translation";
import { useService } from "@web/core/utils/hooks";
import { registry } from "@web/core/registry";
import { patch } from "@web/core/utils/patch";
import { standardFieldProps } from "@web/views/fields/standard_field_props";
import { SelectionField, selectionField } from "@web/views/fields/selection/selection_field";
import { ListRenderer } from "@web/views/list/list_renderer";

const LAYOUT_LISTS = new Set(["sale.order.order_line", "sale.order.procurement_line_ids"]);

// Layouts already fetched in this tab, by list key. A tab is one user's
// session, so the cache cannot leak one user's layout to another.
const layoutCache = new Map();

const emptyLayout = () => ({ optional_columns: null, column_order: [] });

patch(ListRenderer.prototype, {
    setup() {
        super.setup(...arguments);
        const nested = this.props.nestedKeyOptionalFieldsData;
        // Model, form view and field only. Odoo's own key also lists every
        // field of the list, so it would change (and lose the layout) each
        // time a field is added to the view.
        this.lgdLayoutKey =
            nested && LAYOUT_LISTS.has(`${nested.model}.${nested.field}`)
                ? [nested.model, nested.viewMode, this.env.config.viewId, nested.field].join(",")
                : null;
        if (!this.lgdLayoutKey) {
            return;
        }
        this.lgdOrm = useService("orm");
        this.lgdDragged = null;
        onWillStart(async () => {
            if (layoutCache.has(this.lgdLayoutKey)) {
                return;
            }
            let layout = null;
            try {
                layout = await this.lgdOrm.call("lgd.list.layout", "get_layout", [
                    this.lgdLayoutKey,
                ]);
            } catch {
                // Never block the form over a column layout: show the default.
            }
            layoutCache.set(this.lgdLayoutKey, layout || emptyLayout());
        });
    },

    get lgdLayout() {
        if (!layoutCache.has(this.lgdLayoutKey)) {
            layoutCache.set(this.lgdLayoutKey, emptyLayout());
        }
        return layoutCache.get(this.lgdLayoutKey);
    },

    lgdSave(values) {
        this.lgdOrm
            .call("lgd.list.layout", "save_layout", [this.lgdLayoutKey], values)
            .catch(() => {
                this.notificationService.add(
                    _t("Your column layout could not be saved."),
                    { type: "warning" }
                );
            });
    },

    // ── Show / hide ────────────────────────────────────────────────────────
    computeOptionalActiveFields() {
        const saved = this.lgdLayoutKey && this.lgdLayout.optional_columns;
        if (!saved) {
            // No layout saved yet: keep whatever this browser already had.
            return super.computeOptionalActiveFields(...arguments);
        }
        const active = {};
        for (const col of this.allColumns) {
            if (col.type === "field" && col.optional) {
                // A column added to the view after the user saved keeps its default.
                active[col.name] =
                    col.name in saved ? saved[col.name] : col.optional === "show";
            }
        }
        return active;
    },

    saveOptionalActiveFields() {
        if (!this.lgdLayoutKey) {
            return super.saveOptionalActiveFields(...arguments);
        }
        const optional = { ...(this.lgdLayout.optional_columns || {}) };
        for (const col of this.allColumns) {
            if (col.type === "field" && col.optional) {
                optional[col.name] = Boolean(this.optionalActiveFields[col.name]);
            }
        }
        this.lgdLayout.optional_columns = optional;
        this.lgdSave({ optional_columns: optional });
    },

    // ── Order ──────────────────────────────────────────────────────────────
    getActiveColumns(list) {
        const columns = super.getActiveColumns(...arguments);
        if (!this.lgdLayoutKey) {
            return columns;
        }

        return this.lgdSortColumns(
            columns.filter(
                (col) =>
                    col.type !== "button_group" ||
                    list.records.some((record) =>
                        col.buttons.some((button) => !this.evalInvisible(button.invisible, record))
                    )
            )
        );
    },

    lgdIsMovable(col) {
        // Field columns only: the drag handle, buttons and widgets stay put.
        // The copy icon stays beside the Availability column it follows.
        return col.type === "field" && !["handle", "lgd_copy_details"].includes(col.widget);
    },

    /** Arrange the columns in the user's order.
     *  A fixed column (a button such as the (i) next to Product) moves with
     *  the field column just before it, as in the view, so it never ends up
     *  beside a different column. */
    lgdSortColumns(columns) {
        const order = this.lgdLayout.column_order || [];
        if (!order.length) {
            return columns;
        }
        const head = [];
        const units = [];
        for (const col of columns) {
            if (this.lgdIsMovable(col)) {
                units.push({ lead: col, columns: [col] });
            } else if (units.length) {
                units[units.length - 1].columns.push(col);
            } else {
                head.push(col);
            }
        }
        const rank = new Map(order.map((name, index) => [name, index]));
        let previousRank = -1;
        const keyed = units.map((unit, index) => {
            if (rank.has(unit.lead.name)) {
                previousRank = rank.get(unit.lead.name);
                return { unit, index, key: previousRank };
            }
            // Not arranged yet (new column): just after its default neighbour.
            return { unit, index, key: previousRank + 0.5 };
        });
        keyed.sort((a, b) => a.key - b.key || a.index - b.index);
        return [...head, ...keyed.flatMap(({ unit }) => unit.columns)];
    },

    get displayOptionalFields() {
        if (this.lgdLayoutKey) {
            return this.lgdColumnItems.length > 0;
        }
        return super.displayOptionalFields;
    },

    /** Every column the user can see, in their order, for the column picker.
     *  Mandatory columns are listed too, so they can be moved. */
    get lgdColumnItems() {
        const columns = this.allColumns.filter(
            (col) => this.lgdIsMovable(col) && !this.evalColumnInvisible(col.column_invisible)
        );
        return this.lgdSortColumns(columns).map((col) => ({
            name: col.name,
            label: col.label || col.name,
            optional: Boolean(col.optional),
            value: col.optional ? Boolean(this.optionalActiveFields[col.name]) : true,
        }));
    },

    lgdMoveColumn(dragged, target, after) {
        // Reorder the full list, including columns hidden right now, so they
        // keep their position when they come back.
        const names = [
            ...new Set(
                this.lgdSortColumns(this.allColumns.filter((col) => this.lgdIsMovable(col))).map(
                    (col) => col.name
                )
            ),
        ].filter((name) => name !== dragged);
        let index = names.indexOf(target);
        if (index < 0) {
            return;
        }
        if (after) {
            index++;
        }
        names.splice(index, 0, dragged);
        this.lgdLayout.column_order = names;
        this.lgdSave({ column_order: names });
        this.render();
    },

    async lgdResetLayout() {
        layoutCache.set(this.lgdLayoutKey, emptyLayout());
        browser.localStorage.removeItem(this.keyOptionalFields);
        // These are merged into, not replaced, on each render: start clean.
        for (const name of Object.keys(this.optionalActiveFields)) {
            delete this.optionalActiveFields[name];
        }
        this.render();
        try {
            await this.lgdOrm.call("lgd.list.layout", "reset_layout", [this.lgdLayoutKey]);
        } catch {
            this.notificationService.add(_t("Your column layout could not be reset."), {
                type: "warning",
            });
        }
    },

    // ── Drag & drop in the column picker ─────────────────────────────────
    lgdDropAfter(ev) {
        const rect = ev.currentTarget.getBoundingClientRect();
        return ev.clientY > rect.top + rect.height / 2;
    },

    lgdClearDropMarks(el) {
        const list = el?.closest(".o_lgd_col_list");
        for (const item of list?.querySelectorAll(".o_lgd_col_item") || []) {
            item.classList.remove("o_lgd_drop_before", "o_lgd_drop_after", "o_lgd_dragging");
        }
    },

    lgdOnDragStart(ev, name) {
        this.lgdDragged = name;
        ev.dataTransfer.effectAllowed = "move";
        ev.dataTransfer.setData("text/plain", name);
        ev.currentTarget.classList.add("o_lgd_dragging");
    },

    lgdOnDragOver(ev, name) {
        if (!this.lgdDragged) {
            return;
        }
        ev.preventDefault();
        ev.dataTransfer.dropEffect = "move";
        const after = this.lgdDropAfter(ev);
        ev.currentTarget.classList.toggle("o_lgd_drop_before", !after && name !== this.lgdDragged);
        ev.currentTarget.classList.toggle("o_lgd_drop_after", after && name !== this.lgdDragged);
    },

    lgdOnDragLeave(ev) {
        ev.currentTarget.classList.remove("o_lgd_drop_before", "o_lgd_drop_after");
    },

    lgdOnDrop(ev, name) {
        ev.preventDefault();
        const dragged = this.lgdDragged;
        const after = this.lgdDropAfter(ev);
        this.lgdDragged = null;
        this.lgdClearDropMarks(ev.currentTarget);
        if (dragged && dragged !== name) {
            this.lgdMoveColumn(dragged, name, after);
        }
    },

    lgdOnDragEnd(ev) {
        this.lgdDragged = null;
        this.lgdClearDropMarks(ev.currentTarget);
    },
});

// A dropdown that shows its placeholder while the row is not being edited too.
// The standard one leaves an empty list cell blank until it is clicked.
export class LgdSelectionPrompt extends SelectionField {
    static template = "contact_stage_bar.LgdSelectionPrompt";
}

registry.category("fields").add("lgd_selection_prompt", {
    ...selectionField,
    component: LgdSelectionPrompt,
});

// A comma-separated text cut to its first entries plus a count, e.g.
// "Round, Oval +3". Hovering shows all of them.
const SHORT_LIST_LIMIT = 2;

export class LgdShortList extends Component {
    static template = "contact_stage_bar.LgdShortList";
    static props = { ...standardFieldProps };

    get value() {
        return this.props.record.data[this.props.name] || "";
    }
    get items() {
        return this.value ? this.value.split(", ") : [];
    }
    get shown() {
        return this.items.slice(0, SHORT_LIST_LIMIT).join(", ");
    }
    get hiddenCount() {
        return Math.max(this.items.length - SHORT_LIST_LIMIT, 0);
    }
}

registry.category("fields").add("lgd_short_list", {
    component: LgdShortList,
    supportedTypes: ["char"],
});
