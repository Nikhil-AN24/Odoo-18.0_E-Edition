/** @odoo-module **/

import { registry } from "@web/core/registry";
import { Many2OneField, many2OneField } from "@web/views/fields/many2one/many2one_field";
import { _t } from "@web/core/l10n/translation";
import { browser } from "@web/core/browser/browser";
import { CopyButton } from "@web/core/copy_button/copy_button";
import { standardFieldProps } from "@web/views/fields/standard_field_props";
import { Component, xml } from "@odoo/owl";

// "Vendor Company" field widget: a single column that behaves as the normal
// editable vendor picker on active lines, but shows plain read-only "N/A" text
// when the line's Availability is Cancelled or Not available (no vendor to
// source from). The stored vendor is left intact, so restoring the status
// brings it back.
const NA_STATUSES = ["cancelled", "not_available"];

export class VendorCompanyField extends Component {
    static template = "contact_stage_bar.VendorCompanyField";
    static components = { Many2OneField };
    static props = { ...Many2OneField.props };

    get isNA() {
        const status = this.props.record.data.availability_status;
        return NA_STATUSES.includes(status);
    }
}

export const vendorCompanyField = {
    ...many2OneField,
    component: VendorCompanyField,
};

registry.category("fields").add("vendor_company", vendorCompanyField);
class LgdCopyButton extends CopyButton {
    async onClick() {
        try {
            await browser.navigator.clipboard.writeText(this.props.content);
        } catch {
            if (!this.copyThroughTextarea()) {
                return;
            }
        }
        this.showTooltip();
    }

    copyThroughTextarea() {
        const area = document.createElement("textarea");
        area.value = this.props.content;
        area.setAttribute("readonly", "");
        area.style.cssText = "position:fixed; top:0; left:0; opacity:0;";
        document.body.appendChild(area);
        area.select();
        let copied = false;
        try {
            copied = document.execCommand("copy");
        } catch (error) {
            browser.console.warn(error);
        }
        area.remove();
        this.button.el?.focus();
        return copied;
    }
}

// "Copy Details" on an order line: a copy icon that puts the line's stone
// details (lgd_vendor_copy_text) on the clipboard, ready to paste into WhatsApp.
export class LgdCopyDetailsField extends Component {
    static template = xml`
        <span t-if="props.record.data[props.name]" t-att-title="title">
            <LgdCopyButton className="'btn-link p-0'" icon="'fa-copy'"
                           content="props.record.data[props.name]" successText="successText"/>
        </span>`;
    static components = { LgdCopyButton };
    static props = { ...standardFieldProps };

    setup() {
        this.title = _t("Copy details");
        this.successText = _t("Copied");
    }
}

registry.category("fields").add("lgd_copy_details", { component: LgdCopyDetailsField });
