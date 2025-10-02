# Copyright (c) 2021, Frappe and contributors
# For license information, please see LICENSE

from shopify_integration.shopify_integration.doctype.shopify_log.shopify_log import (
	create_log,
)
from shopify_integration.shopify.constants import MODULE_NAME


def create_shopify_log(**kwargs):
	return create_log(module_def=MODULE_NAME, **kwargs)
