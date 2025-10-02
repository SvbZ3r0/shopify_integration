import json
from typing import Dict, Iterable, Iterator, List, Literal, Optional, Tuple

import frappe
from frappe import _
from frappe.utils import cint, cstr, flt, get_datetime, getdate, nowdate
from shopify.collection import PaginatedIterator
from shopify.resources import Order

from shopify_integration.shopify.connection import temp_shopify_session
from shopify_integration.shopify.constants import (
    CUSTOMER_ID_FIELD,
    EVENT_MAPPER,
    ORDER_ID_FIELD,
    ORDER_ITEM_DISCOUNT_FIELD,
    ORDER_NUMBER_FIELD,
    ORDER_STATUS_FIELD,
    SETTING_DOCTYPE,
)
from shopify_integration.shopify.customer import ShopifyCustomer
from shopify_integration.shopify.product import create_items_if_not_exist, get_item_code
from shopify_integration.shopify.utils import create_shopify_log
from shopify_integration.utils.price_list import get_dummy_price_list
from shopify_integration.utils.taxation import get_dummy_tax_category


# ===== Constants =====
DEFAULT_TAX_FIELDS = {
    "sales_tax": "default_sales_tax_account",
    "shipping": "default_shipping_charges_account",
}
DEFAULT_UOM = "Nos"


# ===== Small helpers =====

def _debug(msg: str) -> None:
    # Centralize debug printing to make it easy to flip/route later
    # print(f"[DEBUG] {msg}")
    pass

def _as_pct(rate: float) -> str:
    return f"{rate * 100.0:.2f}%"

def _tax_account_head(title: str, charge_type: Optional[Literal["shipping", "sales_tax"]] = None) -> str:
    tax_account = frappe.db.get_value(
        "Shopify Tax Account", {"parent": SETTING_DOCTYPE, "shopify_tax": title}, "tax_account"
    )
    if not tax_account and charge_type:
        tax_account = frappe.db.get_single_value(SETTING_DOCTYPE, DEFAULT_TAX_FIELDS[charge_type])
    if not tax_account:
        frappe.throw(_("Tax Account not specified for Shopify Tax {0}").format(title))
    return tax_account

def _tax_account_desc(title: str) -> Optional[str]:
    return frappe.db.get_value(
        "Shopify Tax Account", {"parent": SETTING_DOCTYPE, "shopify_tax": title}, "tax_description"
    )

def _line_discount_total(line_item: Dict) -> float:
    return sum(flt(d.get("amount")) for d in (line_item.get("discount_allocations") or []))

def _line_tax_total(line_item: Dict) -> float:
    return sum(flt(t.get("price")) for t in (line_item.get("tax_lines") or []))

def _safe_qty(qty) -> int:
    q = cint(qty)
    return q if q > 0 else 1

def _compute_unit_price(line_item: Dict, taxes_inclusive: bool) -> float:
    price = flt(line_item.get("price"))
    qty = _safe_qty(line_item.get("quantity"))
    total_discount = _line_discount_total(line_item)

    if not taxes_inclusive:
        return price - (total_discount / qty)

    total_taxes = _line_tax_total(line_item)
    return price - (total_taxes + total_discount) / qty

def _ensure_customer_synced(order: Dict) -> None:
    """Create/Update ERPNext Customer & addresses if a Shopify customer id exists."""
    shopify_customer = dict(order.get("customer") or {})
    shopify_customer["billing_address"] = order.get("billing_address", "")
    shopify_customer["shipping_address"] = order.get("shipping_address", "")
    customer_id = shopify_customer.get("id")

    if not customer_id:
        return

    customer = ShopifyCustomer(customer_id=customer_id)
    if not customer.is_synced():
        _debug(f"Creating new customer {customer_id}")
        customer.sync_customer(customer=shopify_customer)
    else:
        _debug(f"Updating existing customer {customer_id}")
        customer.update_existing_addresses(shopify_customer)


# ===== Public API =====

def sync_sales_order(payload: Dict, request_id: Optional[str] = None) -> None:
    order = payload
    frappe.set_user("Administrator")
    frappe.flags.request_id = request_id

    _debug(f"sync_sales_order called for order {order.get('id')}")

    if frappe.db.get_value("Sales Order", filters={ORDER_ID_FIELD: cstr(order["id"])}):
        _debug(f"Order {order.get('id')} already exists, skipping")
        create_shopify_log(status="Invalid", message="Sales order already exists, not synced")
        return

    try:
        _debug(f"Syncing customer for order {order.get('id')}")
        _ensure_customer_synced(order)

        _debug(f"Creating items if not exist for order {order.get('id')}")
        create_items_if_not_exist(order)

        _debug(f"Creating sales order for order {order.get('id')}")
        setting = frappe.get_doc(SETTING_DOCTYPE)
        create_order(order, setting)
        _debug(f"Successfully created sales order for order {order.get('id')}")
    except Exception as e:
        _debug(f"Error syncing order {order.get('id')}: {e}")
        import traceback
        traceback.print_exc()
        create_shopify_log(status="Error", exception=e, rollback=True)
    else:
        create_shopify_log(status="Success")


def create_order(order: Dict, setting, company: Optional[str] = None) -> None:
    # local import to avoid circular dependencies
    from shopify_integration.shopify.fulfillment import create_delivery_note
    from shopify_integration.shopify.invoice import create_sales_invoice

    so = create_sales_order(order, setting, company)
    if not so:
        return

    if order.get("financial_status") == "paid":
        create_sales_invoice(order, setting, so)

    if order.get("fulfillments"):
        create_delivery_note(order, setting, so)


def create_sales_order(shopify_order: Dict, setting, company: Optional[str] = None):
    customer_name = setting.default_customer
    cust = shopify_order.get("customer") or {}
    if cust and cust.get("id"):
        customer_name = frappe.db.get_value("Customer", {CUSTOMER_ID_FIELD: cust.get("id")}, "name") or customer_name

    existing = frappe.db.get_value("Sales Order", {ORDER_ID_FIELD: shopify_order.get("id")}, "name")
    if existing:
        return frappe.get_doc("Sales Order", existing)

    items = get_order_items(
        shopify_order.get("line_items") or [],
        setting,
        getdate(shopify_order.get("created_at")),
        taxes_inclusive=bool(shopify_order.get("taxes_included")),
    )

    if not items:
        message = (
            "Following items exist in the Shopify order but relevant records were "
            "not found in the Shopify Product master"
        )
        # (Behavior preserved - placeholder for missing items list)
        product_not_exists: List[str] = []
        message += "\n" + ", ".join(product_not_exists)
        create_shopify_log(status="Error", exception=message, rollback=True)
        return ""

    taxes = get_order_taxes(shopify_order, setting, items)

    so = frappe.get_doc(
        {
            "doctype": "Sales Order",
            "naming_series": setting.sales_order_series or "SO-Shopify-",
            ORDER_ID_FIELD: str(shopify_order.get("id")),
            ORDER_NUMBER_FIELD: shopify_order.get("name"),
            "customer": customer_name,
            "transaction_date": getdate(shopify_order.get("created_at")) or nowdate(),
            "delivery_date": getdate(shopify_order.get("created_at")) or nowdate(),
            "company": setting.company,
            "selling_price_list": get_dummy_price_list(),
            "ignore_pricing_rule": 1,
            "items": items,
            "taxes": taxes,
            "tax_category": get_dummy_tax_category(),
        }
    )

    if company:
        so.update({"company": company, "status": "Draft"})
    so.flags.ignore_mandatory = True
    so.flags.shopiy_order_json = json.dumps(shopify_order)  # (typo preserved if relied upon elsewhere)
    so.save(ignore_permissions=True)
    so.submit()

    if shopify_order.get("note"):
        so.add_comment(text=f"Order Note: {shopify_order.get('note')}")

    return so


def get_order_items(
    order_items: Iterable[Dict],
    setting,
    delivery_date,
    taxes_inclusive: bool,
) -> List[Dict]:
    items: List[Dict] = []
    all_product_exists = True  # preserved logic

    for li in order_items:
        if not li.get("product_exists"):
            all_product_exists = False
            # (We keep collecting, but mirror original behavior by clearing items if any missing)
            continue

        if all_product_exists:
            item_code = get_item_code(li)
            qty = _safe_qty(li.get("quantity"))
            items.append(
                {
                    "item_code": item_code,
                    "item_name": li.get("name"),
                    "rate": _compute_unit_price(li, taxes_inclusive),
                    "delivery_date": delivery_date,
                    "qty": qty,
                    "stock_uom": li.get("uom") or DEFAULT_UOM,
                    "warehouse": setting.warehouse,
                    ORDER_ITEM_DISCOUNT_FIELD: (_line_discount_total(li) / qty),
                }
            )
        else:
            items = []  # if any product is missing, purge list (behavior preserved)

    return items


def get_order_taxes(shopify_order: Dict, setting, items: List[Dict]) -> List[Dict]:
    taxes: List[Dict] = []
    line_items = shopify_order.get("line_items") or []

    # Collect all tax lines with their rates
    tax_collection = {}  # key: (title, rate) -> {amount: float, items: {item_code: price}}

    # Item-level taxes
    for li in line_items:
        item_code = get_item_code(li)
        for t in (li.get("tax_lines") or []):
            title, rate, price = str(t.get("title")), flt(t.get("rate")), flt(t.get("price"))
            key = (title, rate)
            if key not in tax_collection:
                tax_collection[key] = {"amount": 0.0, "items": {}}
            tax_collection[key]["amount"] += price
            tax_collection[key]["items"][item_code] = tax_collection[key]["items"].get(item_code, 0.0) + price

    # Shipping charges & their taxes
    update_taxes_with_shipping_lines(
        tax_collection,
        shopify_order.get("shipping_lines") or [],
        setting,
        items,
        taxes_inclusive=bool(shopify_order.get("taxes_included")),
    )

    # Convert tax_collection to tax rows with "On Net Total" charge type
    for (title, rate), data in tax_collection.items():
        desc = _tax_account_desc(title) or f"{title} - {_as_pct(rate)}"
        taxes.append({
            "charge_type": "On Net Total",
            "account_head": _tax_account_head(title, "sales_tax"),
            "description": desc,
            "rate": rate * 100,  # Convert to percentage
            "cost_center": setting.cost_center,
            "included_in_print_rate": 0,
            "dont_recompute_tax": 0,  # Let ERPNext calculate
        })

    return taxes


def consolidate_order_taxes(taxes: List[Dict]) -> Iterable[Dict]:
    by_account: Dict[str, Dict] = {}
    for tax in taxes:
        acc = tax["account_head"]
        bucket = by_account.setdefault(
            acc,
            {
                "charge_type": "Actual",
                "account_head": acc,
                "description": tax.get("description"),
                "cost_center": tax.get("cost_center"),
                "included_in_print_rate": 0,
                "dont_recompute_tax": 1,
                "tax_amount": 0.0,
                "item_wise_tax_detail": {},
            },
        )
        bucket["tax_amount"] += flt(tax.get("tax_amount"))
        if tax.get("item_wise_tax_detail"):
            bucket["item_wise_tax_detail"].update(tax["item_wise_tax_detail"])
    return by_account.values()


def update_taxes_with_shipping_lines(
    tax_collection: Dict,
    shipping_lines: Iterable[Dict],
    setting,
    items: List[Dict],
    taxes_inclusive: bool = False,
) -> None:
    """Shipping lines represent shipping details (each contains tax_lines).

    Adds shipping charges and their taxes to the tax_collection dict.
    """
    shipping_as_item = cint(setting.add_shipping_as_item) and setting.shipping_item

    for charge in shipping_lines:
        price = flt(charge.get("price"))
        if not price:
            # still process tax rows below if present
            pass
        # Discounts & taxes on shipping
        ship_discount = sum(flt(d.get("amount")) for d in (charge.get("discount_allocations") or []))
        ship_tax_total = sum(flt(t.get("price")) for t in (charge.get("tax_lines") or []))

        net_shipping = price - ship_discount
        if taxes_inclusive:
            net_shipping -= ship_tax_total

        if price and shipping_as_item:
            # Add shipping as an item so taxes can be calculated on it
            items.append(
                {
                    "item_code": setting.shipping_item,
                    "rate": net_shipping,
                    "delivery_date": items[-1]["delivery_date"] if items else nowdate(),
                    "qty": 1,
                    "stock_uom": DEFAULT_UOM,
                    "warehouse": setting.warehouse,
                }
            )

        # Shipping tax lines - add to tax_collection
        for t in (charge.get("tax_lines") or []):
            title, rate, amount = str(t.get("title")), flt(t.get("rate")), flt(t.get("price"))
            key = (title, rate)

            if key not in tax_collection:
                tax_collection[key] = {"amount": 0.0, "items": {}}
            tax_collection[key]["amount"] += amount

            # If shipping is an item, track it in the tax collection
            if shipping_as_item:
                item_code = setting.shipping_item
                tax_collection[key]["items"][item_code] = tax_collection[key]["items"].get(item_code, 0.0) + amount


def get_sales_order(order_id: str):
    """Get ERPNext Sales Order by Shopify order id."""
    sales_order = frappe.db.get_value("Sales Order", filters={ORDER_ID_FIELD: order_id})
    if sales_order:
        return frappe.get_doc("Sales Order", sales_order)


def cancel_order(payload: Dict, request_id: Optional[str] = None) -> None:
    """Handle order/cancelled webhook.

    Updates ORDER_STATUS_FIELD on SI/DN, cancels SO if no SI/DN exist.
    """
    frappe.set_user("Administrator")
    frappe.flags.request_id = request_id

    order = payload

    try:
        order_id = order["id"]
        order_status = order.get("financial_status")

        sales_order = get_sales_order(order_id)
        if not sales_order:
            create_shopify_log(status="Invalid", message="Sales Order does not exist")
            return

        sales_invoice = frappe.db.get_value("Sales Invoice", filters={ORDER_ID_FIELD: order_id})
        delivery_notes = frappe.db.get_list("Delivery Note", filters={ORDER_ID_FIELD: order_id})

        if sales_invoice:
            frappe.db.set_value("Sales Invoice", sales_invoice, ORDER_STATUS_FIELD, order_status)

        for dn in delivery_notes or []:
            frappe.db.set_value("Delivery Note", dn.name, ORDER_STATUS_FIELD, order_status)

        if not sales_invoice and not delivery_notes and sales_order.docstatus == 1:
            sales_order.cancel()
        else:
            frappe.db.set_value("Sales Order", sales_order.name, ORDER_STATUS_FIELD, order_status)

    except Exception as e:
        create_shopify_log(status="Error", exception=e)
    else:
        create_shopify_log(status="Success")


@temp_shopify_session
def sync_old_orders() -> None:
    shopify_setting = frappe.get_cached_doc(SETTING_DOCTYPE)
    if not cint(shopify_setting.sync_old_orders):
        return

    orders = _fetch_old_orders(shopify_setting.old_orders_from, shopify_setting.old_orders_to)

    for order in orders:
        log = create_shopify_log(
            method=EVENT_MAPPER["orders/create"], request_data=json.dumps(order), make_new=True
        )
        sync_sales_order(order, request_id=log.name)

    shopify_setting = frappe.get_doc(SETTING_DOCTYPE)
    shopify_setting.sync_old_orders = 0
    shopify_setting.save()


def _fetch_old_orders(from_time, to_time) -> Iterator[Dict]:
    """Yield Shopify orders within a time window (iterator to avoid rate-limit spikes)."""
    from_time_iso = get_datetime(from_time).astimezone().isoformat()
    to_time_iso = get_datetime(to_time).astimezone().isoformat()

    orders_iterator = PaginatedIterator(
        Order.find(status="any", created_at_min=from_time_iso, created_at_max=to_time_iso, limit=250)
    )

    for page in orders_iterator:
        for order in page:
            yield order.to_dict()
