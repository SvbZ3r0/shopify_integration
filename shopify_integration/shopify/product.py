from typing import Dict, Iterable, List, Optional, Tuple

import frappe
from frappe import _, msgprint
from frappe.utils import cint, cstr
from frappe.utils.nestedset import get_root_of
from shopify.resources import Product, Variant

from shopify_integration.shopify_integration.doctype.shopify_item import shopify_item
from shopify_integration.shopify.connection import temp_shopify_session
from shopify_integration.shopify.constants import (
    ITEM_SELLING_RATE_FIELD,
    MODULE_NAME,
    SETTING_DOCTYPE,
    SHOPIFY_VARIANTS_ATTR_LIST,
    SUPPLIER_ID_FIELD,
    WEIGHT_TO_ERPNEXT_UOM_MAP,
)
from shopify_integration.shopify.utils import create_shopify_log


# ===== Small helpers =====

def _debug(msg: str) -> None:
    print(f"[DEBUG] {msg}")

def _safe_str(val) -> str:
    return str(val).strip() if val is not None else ""

def _first_variant(product_dict: Dict) -> Dict:
    return (product_dict.get("variants") or [{}])[0]

def _metafields(shopify_obj):
    """Safe metafields fetch that won’t blow up if not present."""
    try:
        return shopify_obj.metafields() if hasattr(shopify_obj, "metafields") else []
    except Exception:
        return []

def _get_sku(product_dict: Dict) -> str:
    if product_dict.get("variants"):
        return _safe_str(product_dict["variants"][0].get("sku"))
    return ""

def _get_item_image(product_dict: Dict) -> Optional[str]:
    image = product_dict.get("image") or {}
    return image.get("src")

def _has_variants(product_dict: Dict) -> bool:
    options = product_dict.get("options") or []
    return bool(options and "Default Title" not in (options[0].get("values") or []))

def _erp_weight_uom(shopify_weight_uom: Optional[str]) -> Optional[str]:
    if not shopify_weight_uom:
        return None
    return WEIGHT_TO_ERPNEXT_UOM_MAP.get(shopify_weight_uom)

def _india_compliance_installed() -> bool:
    return "india_compliance" in frappe.get_installed_apps()

def _msg_log_error_and_return_false(msg: str, *, product: Product, item) -> None:
    msgprint(msg, title="Note", indicator="orange")
    create_shopify_log(status="Error", request_data=product.to_dict(), message=msg, method="upload_erpnext_item")

def _append_missing_attribute_or_throw(i: int, template_item, item, variant_attributes: Dict):
    try:
        variant_attributes[f"option{i+1}"] = item.attributes[i].attribute_value
    except IndexError:
        frappe.throw(_("Shopify Error: Missing value for attribute {}").format(template_item.attributes[i].attribute))


class ShopifyProduct:
    def __init__(
        self,
        product_id: str,
        variant_id: Optional[str] = None,
        sku: Optional[str] = None,
        has_variants: Optional[int] = 0,
    ):
        self.product_id = _safe_str(product_id)
        self.variant_id = _safe_str(variant_id) if variant_id else None
        self.sku = _safe_str(sku) if sku else None
        self.has_variants = has_variants
        self.setting = frappe.get_doc(SETTING_DOCTYPE)

        if not self.setting.is_enabled():
            frappe.throw(_("Can not create Shopify product when integration is disabled."))

    def is_synced(self) -> bool:
        return shopify_item.is_synced(
            MODULE_NAME, integration_item_code=self.product_id, variant_id=self.variant_id, sku=self.sku,
        )

    def get_erpnext_item(self):
        return shopify_item.get_erpnext_item(
            MODULE_NAME,
            integration_item_code=self.product_id,
            variant_id=self.variant_id,
            sku=self.sku,
            has_variants=self.has_variants,
        )

    @temp_shopify_session
    def sync_product(self):
        if self.is_synced():
            return

        shopify_product = Product.find(self.product_id)
        product_dict = shopify_product.to_dict()

        # Extract brand from product metafields once and stash it
        product_dict["_brand"] = self._extract_brand(shopify_product)

        self._make_item(product_dict)

    # ----- Brand & HSN helpers -----

    def _extract_brand(self, shopify_product) -> Optional[str]:
        """Extract brand (namespace=custom, key=brand) and ensure Brand exists."""
        for mf in _metafields(shopify_product):
            d = mf.to_dict()
            if d.get("namespace") == "custom" and d.get("key") == "brand":
                brand_name = _safe_str(d.get("value"))
                return self._ensure_brand_exists(brand_name) if brand_name else None
        return None

    def _ensure_brand_exists(self, brand_name: str) -> Optional[str]:
        if not brand_name:
            return None
        if not frappe.db.exists("Brand", brand_name):
            try:
                frappe.get_doc({"doctype": "Brand", "brand": brand_name}).insert(ignore_permissions=True)
            except Exception:
                return None
        return brand_name

    def _hsn_from_variant(self, variant_id: str) -> Optional[str]:
        """Read variant metafields (global.harmonized_system_code) and resolve GST HSN Code name."""
        try:
            variant = Variant.find(variant_id)
        except Exception:
            return None

        for mf in _metafields(variant):
            d = mf.to_dict()
            if d.get("namespace") == "global" and d.get("key") == "harmonized_system_code":
                hsn_value = _safe_str(d.get("value"))
                if not hsn_value:
                    break
                if frappe.db.exists("GST HSN Code", hsn_value):
                    return hsn_value
                # Try lookup by field
                return frappe.db.get_value("GST HSN Code", {"hsn_code": hsn_value}, "name")
        return None

    # ----- Item creation flow -----

    def _make_item(self, product_dict: Dict):
        _add_weight_details(product_dict)
        warehouse = self.setting.warehouse

        if _has_variants(product_dict):
            self.has_variants = 1
            attributes = self._create_attribute(product_dict)

            # Extract HSN from first variant for template
            first_variant_id = _first_variant(product_dict).get("id")
            hsn_code = self._hsn_from_variant(first_variant_id) if first_variant_id else None

            if not hsn_code and _india_compliance_installed():
                product_title = product_dict.get("title", "Unknown")
                frappe.throw(
                    _(
                        "HSN/SAC Code not found for product '{0}' (ID: {1}).<br><br>"
                        "Please add the HSN code as a metafield in Shopify:<br>"
                        "- Namespace: <b>global</b><br>"
                        "- Key: <b>harmonized_system_code</b><br>"
                        "- Value: Your HSN code<br><br>"
                        "Add this metafield to the product variant in Shopify and try syncing again."
                    ).format(product_title, product_dict.get("id"))
                )

            self._create_item(product_dict, warehouse, 1, attributes, hsn_code=hsn_code)
            self._create_item_variants(product_dict, warehouse, attributes)
        else:
            product_dict["variant_id"] = _first_variant(product_dict).get("id")
            self._create_item(product_dict, warehouse)

    def _create_attribute(self, product_dict: Dict) -> List[Dict]:
        """Ensure attributes and values exist; return attribute spec for Item doctype."""
        attribute_spec: List[Dict] = []
        for opt in product_dict.get("options") or []:
            name = opt.get("name")
            values = opt.get("values") or []

            if not frappe.db.get_value("Item Attribute", name, "name"):
                frappe.get_doc(
                    {
                        "doctype": "Item Attribute",
                        "attribute_name": name,
                        "item_attribute_values": [{"attribute_value": v, "abbr": v} for v in values],
                    }
                ).insert()
                attribute_spec.append({"attribute": name})
                continue

            item_attr = frappe.get_doc("Item Attribute", name)
            if not item_attr.numeric_values:
                self._set_new_attribute_values(item_attr, values)
                item_attr.save()
                attribute_spec.append({"attribute": name})
            else:
                attribute_spec.append(
                    {
                        "attribute": name,
                        "from_range": item_attr.get("from_range"),
                        "to_range": item_attr.get("to_range"),
                        "increment": item_attr.get("increment"),
                        "numeric_values": item_attr.get("numeric_values"),
                    }
                )
        return attribute_spec

    def _set_new_attribute_values(self, item_attr, values: Iterable[str]) -> None:
        existing = {(d.abbr or "").lower(): True for d in item_attr.item_attribute_values}
        existing.update({(d.attribute_value or "").lower(): True for d in item_attr.item_attribute_values})
        for v in values:
            key = (v or "").lower()
            if key and key not in existing:
                item_attr.append("item_attribute_values", {"attribute_value": v, "abbr": v})

    def _create_item(
        self,
        product_dict: Dict,
        warehouse: str,
        has_variant: int = 0,
        attributes: Optional[List[Dict]] = None,
        variant_of: Optional[str] = None,
        hsn_code: Optional[str] = None,
    ):
        # Brand (from sync) & base title
        brand = _safe_str(product_dict.get("_brand"))
        base_title = _safe_str(product_dict.get("title"))

        # Item code logic stays the same semantically
        if has_variant:
            # Template item uses "Brand - Title" else Title else product id
            item_code = f"{brand} - {base_title}" if brand else (base_title or cstr(product_dict.get("id")))
            sku = None
        else:
            sku = product_dict.get("sku") or _get_sku(product_dict)
            item_code = cstr(sku) if sku else cstr(product_dict.get("id"))

        item_name = base_title

        # Weight/UOM handling
        erp_weight_uom = _erp_weight_uom(product_dict.get("weight_unit"))

        item_dict = {
            "variant_of": variant_of,
            "is_stock_item": 1,
            "item_code": item_code,
            "item_name": item_name,
            "description": product_dict.get("body_html") or product_dict.get("title"),
            "item_group": self._get_item_group(product_dict.get("product_type")),
            "has_variants": has_variant,
            "attributes": attributes or [],
            "stock_uom": product_dict.get("uom") or _("Nos"),
            "default_warehouse": warehouse,
            "image": _get_item_image(product_dict),
            "weight_uom": erp_weight_uom,
            "weight_per_unit": product_dict.get("weight"),
            "default_supplier": self._get_supplier(product_dict),
        }

        if brand:
            item_dict["brand"] = brand
        if hsn_code:
            item_dict["gst_hsn_code"] = hsn_code

        integration_item_code = product_dict["id"]
        variant_id = product_dict.get("variant_id", "")

        if not _match_sku_and_link_item(
            sku, integration_item_code, variant_id, variant_of=variant_of, has_variant=has_variant
        ):
            shopify_item.create_shopify_item(
                MODULE_NAME,
                integration_item_code,
                item_dict,
                variant_id=variant_id,
                sku=sku,
                variant_of=variant_of,
                has_variants=has_variant,
            )

    def _create_item_variants(self, product_dict: Dict, warehouse: str, attributes: List[Dict]):
        template_item = shopify_item.get_erpnext_item(
            MODULE_NAME, integration_item_code=product_dict.get("id"), has_variants=1
        )
        if not template_item:
            return

        for variant in product_dict.get("variants") or []:
            variant_id = variant.get("id")

            # HSN from variant metafields
            hsn_code = self._hsn_from_variant(variant_id)

            shopify_item_variant = {
                "id": product_dict.get("id"),
                "variant_id": variant_id,
                "item_code": variant_id,
                "title": _safe_str(product_dict.get("title")) + "-" + _safe_str(variant.get("title")),
                "product_type": product_dict.get("product_type"),
                "sku": variant.get("sku"),
                "uom": template_item.stock_uom or _("Nos"),
                "item_price": variant.get("price"),
                "weight_unit": variant.get("weight_unit"),
                "weight": variant.get("weight"),
            }

            # Map up to the first 3 Shopify attributes to ERP attributes
            for i, variant_attr in enumerate(SHOPIFY_VARIANTS_ATTR_LIST):
                if i >= len(attributes):
                    break
                if variant.get(variant_attr):
                    attributes[i].update(
                        {"attribute_value": self._get_attribute_value(variant.get(variant_attr), attributes[i])}
                    )

            self._create_item(shopify_item_variant, warehouse, 0, attributes, template_item.name, hsn_code=hsn_code)

    def _get_attribute_value(self, variant_attr_val, attribute):
        res = frappe.db.sql(
            """select attribute_value from `tabItem Attribute Value`
               where parent = %s and (abbr = %s or attribute_value = %s)""",
            (attribute["attribute"], variant_attr_val, variant_attr_val),
            as_list=1,
        )
        return res[0][0] if res else cint(variant_attr_val)

    def _get_item_group(self, product_type: Optional[str] = None) -> str:
        parent = self.setting.default_item_group or get_root_of("Item Group")
        if not product_type:
            return parent
        if frappe.db.get_value("Item Group", product_type, "name"):
            return product_type
        ig = frappe.get_doc(
            {
                "doctype": "Item Group",
                "item_group_name": product_type,
                "parent_item_group": parent,
                "is_group": "No",
            }
        ).insert()
        return ig.name

    def _get_supplier(self, product_dict: Dict) -> str:
        vendor = _safe_str(product_dict.get("vendor"))
        if not vendor:
            return ""
        supplier = frappe.db.sql(
            """select name from tabSupplier where name = %s or {field} = %s""".format(field=SUPPLIER_ID_FIELD),
            (vendor, vendor.lower()),
            as_list=1,
        )
        if supplier:
            return vendor
        supplier_doc = frappe.get_doc(
            {
                "doctype": "Supplier",
                "supplier_name": vendor,
                SUPPLIER_ID_FIELD: vendor.lower(),
                "supplier_group": self._get_supplier_group(),
            }
        ).insert()
        return supplier_doc.name

    def _get_supplier_group(self) -> str:
        sg = frappe.db.get_value("Supplier Group", _("Shopify Supplier"))
        if not sg:
            sg = frappe.get_doc({"doctype": "Supplier Group", "supplier_group_name": _("Shopify Supplier")}).insert()
            return sg.name
        return sg


# ===== standalone helpers =====

def _add_weight_details(product_dict: Dict) -> None:
    v0 = _first_variant(product_dict)
    if v0:
        product_dict["weight"] = v0.get("weight")
        product_dict["weight_unit"] = v0.get("weight_unit")


def _match_sku_and_link_item(
    sku, product_id, variant_id, variant_of=None, has_variant=False
) -> bool:
    """Try to match new item with existing Item via SKU==item_code; link Shopify Item if found."""
    if not sku or variant_of or has_variant:
        return False

    item_name = frappe.db.get_value("Item", {"item_code": sku})
    if not item_name:
        return False

    try:
        si = frappe.get_doc(
            {
                "doctype": "Shopify Item",
                "integration": MODULE_NAME,
                "erpnext_item_code": item_name,
                "integration_item_code": product_id,
                "has_variants": 0,
                "variant_id": cstr(variant_id),
                "sku": sku,
            }
        )
        si.insert()
        return True
    except Exception:
        return False


def create_items_if_not_exist(order: Dict):
    """Sync all items from a Shopify order that aren’t already synced."""
    for li in order.get("line_items", []):
        product = ShopifyProduct(
            product_id=li["product_id"], variant_id=li.get("variant_id"), sku=li.get("sku")
        )
        if not product.is_synced():
            product.sync_product()


def get_item_code(shopify_item_dict: Dict):
    """Get ERPNext Item.item_code from a Shopify line (needs product_id & variant_id/sku)."""
    item = shopify_item.get_erpnext_item(
        integration=MODULE_NAME,
        integration_item_code=shopify_item_dict.get("product_id"),
        variant_id=shopify_item_dict.get("variant_id"),
        sku=shopify_item_dict.get("sku"),
    )
    if item:
        return item.item_code


@temp_shopify_session
def upload_erpnext_item(doc, method=None):
    """Hook: push new Item/updates to Shopify based on settings."""
    template_item = item = doc  # aliases
    if item.flags.from_integration:
        return

    setting = frappe.get_doc(SETTING_DOCTYPE)
    if not setting.is_enabled() or not setting.upload_erpnext_items:
        return
    if frappe.flags.in_import:
        return
    if item.has_variants:
        return
    if len(item.attributes) > 3:
        msgprint(_("Template items/Items with 4 or more attributes can not be uploaded to Shopify."))
        return
    if doc.variant_of and not setting.upload_variants_as_items:
        msgprint(_("Enable variant sync in setting to upload item to Shopify."))
        return

    if item.variant_of:
        template_item = frappe.get_doc("Item", item.variant_of)

    product_id = frappe.db.get_value(
        "Shopify Item",
        {"erpnext_item_code": template_item.name, "integration": MODULE_NAME},
        "integration_item_code",
    )
    is_new = not bool(product_id)

    if is_new:
        product = Product()
        product.published = False
        product.status = "active" if setting.sync_new_item_as_active else "draft"

        map_erpnext_item_to_shopify(shopify_product=product, erpnext_item=template_item)
        is_successful = product.save()

        if is_successful:
            # default variant properties
            update_default_variant_properties(
                product,
                sku=template_item.item_code,
                price=template_item.get(ITEM_SELLING_RATE_FIELD),
                is_stock_item=template_item.is_stock_item,
            )
            if item.variant_of:
                variant_attributes = _build_variant_payload_and_options(product, template_item, item)
                product.save()  # push variant
            else:
                variant_attributes = None

            # Link both item and (if applicable) its template
            ecom_items = list(set([item, template_item]))
            for d in ecom_items:
                frappe.get_doc(
                    {
                        "doctype": "Shopify Item",
                        "erpnext_item_code": d.name,
                        "integration": MODULE_NAME,
                        "integration_item_code": str(product.id),
                        "variant_id": "" if d.has_variants else str(product.variants[0].id),
                        "sku": "" if d.has_variants else str(product.variants[0].sku),
                        "has_variants": d.has_variants,
                        "variant_of": d.variant_of,
                    }
                ).insert()

        write_upload_log(status=is_successful, product=product, item=item)
        return

    # Update existing
    if not frappe.db.exists("Shopify Item", {"integration_item_code": product_id}):
        _debug(f"Shopify Item row missing for product {product_id} (will still try update)")

    product = Product.find(product_id)
    if not product:
        _msg_log_error_and_return_false(_("Failed to find Shopify product to update."), product=Product(), item=item)
        return

    map_erpnext_item_to_shopify(shopify_product=product, erpnext_item=template_item)
    if not item.variant_of:
        update_default_variant_properties(
            product, is_stock_item=template_item.is_stock_item, price=item.get(ITEM_SELLING_RATE_FIELD)
        )
        variant_attributes = None
    else:
        variant_attributes = _build_variant_payload_and_options(product, template_item, item)

    is_successful = product.save()
    if is_successful and item.variant_of and variant_attributes:
        map_erpnext_variant_to_shopify_variant(product, item, variant_attributes)

    write_upload_log(status=is_successful, product=product, item=item, action="Updated")


def _build_variant_payload_and_options(product: Product, template_item, item) -> Dict:
    """Build options (max 3) and one variant payload, append to product, and return the payload."""
    product.options = []
    variant_attributes = {"title": template_item.item_name, "sku": item.item_code, "price": item.get(ITEM_SELLING_RATE_FIELD)}
    max_index_range = min(3, len(template_item.attributes))
    for i in range(max_index_range):
        attr = template_item.attributes[i]
        product.options.append(
            {
                "name": attr.attribute,
                "values": frappe.db.get_all("Item Attribute Value", {"parent": attr.attribute}, pluck="attribute_value"),
            }
        )
        _append_missing_attribute_or_throw(i, template_item, item, variant_attributes)
    product.variants = []  # reset to avoid duplicates
    product.variants.append(Variant(variant_attributes))
    return variant_attributes


def map_erpnext_variant_to_shopify_variant(
    shopify_product: Product, erpnext_item, variant_attributes
):
    variant_product_id = frappe.db.get_value(
        "Shopify Item",
        {"erpnext_item_code": erpnext_item.name, "integration": MODULE_NAME},
        "integration_item_code",
    )
    if not variant_product_id:
        for variant in shopify_product.variants:
            if (
                getattr(variant, "option1", None) == variant_attributes.get("option1")
                and getattr(variant, "option2", None) == variant_attributes.get("option2")
                and getattr(variant, "option3", None) == variant_attributes.get("option3")
            ):
                variant_product_id = str(variant.id)
                if not frappe.flags.in_test:
                    frappe.get_doc(
                        {
                            "doctype": "Shopify Item",
                            "erpnext_item_code": erpnext_item.name,
                            "integration": MODULE_NAME,
                            "integration_item_code": str(shopify_product.id),
                            "variant_id": variant_product_id,
                            "sku": str(getattr(variant, "sku", "")),
                            "variant_of": erpnext_item.variant_of,
                        }
                    ).insert()
                break
        if not variant_product_id:
            msgprint(_("Shopify: Couldn't sync item variant."))
    return variant_product_id


def map_erpnext_item_to_shopify(shopify_product: Product, erpnext_item):
    """Map ERPNext fields to Shopify (both for create & update)."""
    shopify_product.title = erpnext_item.item_name
    shopify_product.body_html = erpnext_item.description
    shopify_product.product_type = erpnext_item.item_group

    # weight/unit
    if erpnext_item.weight_uom in WEIGHT_TO_ERPNEXT_UOM_MAP.values():
        # reverse lookup
        uom = get_shopify_weight_uom(erpnext_weight_uom=erpnext_item.weight_uom)
        shopify_product.weight = erpnext_item.weight_per_unit
        shopify_product.weight_unit = uom

    # status
    if erpnext_item.disabled:
        shopify_product.status = "draft"
        shopify_product.published = False
        msgprint(_("Status of linked Shopify product is changed to Draft."))


def get_shopify_weight_uom(erpnext_weight_uom: str) -> str:
    for shopify_uom, erpnext_uom in WEIGHT_TO_ERPNEXT_UOM_MAP.items():
        if erpnext_uom == erpnext_weight_uom:
            return shopify_uom


def update_default_variant_properties(
    shopify_product: Product,
    is_stock_item: bool,
    sku: Optional[str] = None,
    price: Optional[float] = None,
):
    """After saving Product, Shopify creates default variant—set sku/price & inventory management."""
    default_variant: Variant = shopify_product.variants[0]

    if is_stock_item:
        default_variant.inventory_management = "Shopify"
    if price is not None:
        default_variant.price = price
    if sku is not None:
        default_variant.sku = sku


def write_upload_log(status: bool, product: Product, item, action="Created") -> None:
    if not status:
        msg = _("Failed to upload item to Shopify") + "<br>"
        try:
            # `full_messages()` can be missing if errors is plain list/dict in some libs
            messages = getattr(product.errors, "full_messages", lambda: [])()
            joined = ", ".join(messages) if messages else _safe_str(getattr(product, "errors", ""))
        except Exception:
            joined = _safe_str(getattr(product, "errors", ""))
        msg += _("Shopify reported errors:") + " " + joined
        msgprint(msg, title="Note", indicator="orange")
        create_shopify_log(status="Error", request_data=product.to_dict(), message=msg, method="upload_erpnext_item")
    else:
        create_shopify_log(
            status="Success",
            request_data=product.to_dict(),
            message=f"{action} Item: {item.name}, shopify product: {product.id}",
            method="upload_erpnext_item",
        )
