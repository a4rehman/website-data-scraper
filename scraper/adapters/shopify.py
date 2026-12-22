import json
import re
from typing import List, Dict, Any, Optional
from urllib.parse import urlparse
import config
from scraper.adapters.base import ProductAdapter
from scraper.cleaners import (
    normalize_universal_product,
    normalize_price,
    calculate_discount_percentage,
    process_images,
    extract_material_and_pieces,
    clean_html_description
)
from scraper.utils import fetch_json, fetch_html, logger

# Cache of resolved store currency, keyed by scheme://host (one probe per store per process)
_STORE_CURRENCY_CACHE: Dict[str, str] = {}

# Ordered from most to least specific to avoid false positives
_CURRENCY_PATTERNS = [
    re.compile(r'Shopify\.currency\s*=\s*\{[^}]*?["\']active["\']\s*:\s*["\']([A-Za-z]{3})["\']'),
    re.compile(r'["\']priceCurrency["\']\s*:\s*["\']([A-Za-z]{3})["\']'),
    re.compile(r'["\']currency["\']\s*:\s*["\']([A-Za-z]{3})["\']'),
]


class ShopifyAdapter(ProductAdapter):
    name: str = "Shopify"

    def _get_store_currency(self, root: str) -> str:
        """
        Resolves the store's active currency with a small number of cached requests.

        The collection listing endpoint (/collections/all/products.json) omits
        `price_currency`, so bulk scrapes have no per-product currency. A single
        storefront probe recovers it from schema.org JSON-LD (`priceCurrency`) or
        the theme's `Shopify.currency.active`. Never guesses: returns "" when unknown.
        """
        if not root:
            return ""
        if root in _STORE_CURRENCY_CACHE:
            return _STORE_CURRENCY_CACHE[root]

        currency = ""
        # /collections/all is preferred: it always contains product JSON-LD with priceCurrency.
        for probe_url in (f"{root}/collections/all", f"{root}/"):
            try:
                html = fetch_html(probe_url)
            except Exception as exc:
                logger.debug(f"Currency probe failed for {probe_url}: {exc}")
                continue
            if not html:
                continue
            for pattern in _CURRENCY_PATTERNS:
                match = pattern.search(html)
                if match:
                    candidate = match.group(1).upper()
                    if candidate.isalpha() and len(candidate) == 3:
                        currency = candidate
                        break
            if currency:
                break

        if currency:
            logger.info(f"Resolved store currency for {root}: {currency}")
        else:
            logger.warning(f"Could not resolve store currency for {root}; currency will be left empty.")
        _STORE_CURRENCY_CACHE[root] = currency
        return currency

    def can_handle(self, url: str, html: Optional[str] = None) -> bool:
        if "myshopify.com" in url.lower():
            return True
        if html:
            if "cdn.shopify.com" in html or "window.Shopify" in html or "Shopify.theme" in html or "/products.json" in html:
                return True

        # URL-only detection. This matters because adapter selection must not
        # silently degrade to the generic fallback just because the preview
        # fetch was rate-limited (429) or timed out — that produced garbage
        # titles such as "Rs.2,990" from unrelated page text.
        try:
            parsed = urlparse(url)
            path = parsed.path.lower()
            if "/collections/" in path or path.endswith("/products.json"):
                return True
            if path.startswith("/cart") or path.startswith("/checkout"):
                return True
            # Shopify appends ?variant=<id> to product links
            if "/products/" in path and "variant=" in (parsed.query or ""):
                return True
        except Exception:
            pass
        return False

    def analyze_url(self, url: str, html: Optional[str] = None) -> Dict[str, Any]:
        parsed = urlparse(url)
        path = parsed.path.lower()
        
        if "/products/" in path:
            page_type = "Product"
        elif "/collections/" in path:
            page_type = "Collection"
        elif "/search" in path:
            page_type = "Search"
        else:
            page_type = "Catalog / Store Root"

        return {
            "domain": parsed.netloc.replace("www.", ""),
            "platform": "Shopify",
            "page_type": page_type,
            "requires_js": False,
            "has_jsonld": True,
            "public_api_available": True,
            "extraction_method": "Shopify JSON API (/products.json) & JSON-LD"
        }

    def discover_products(
        self,
        url: str,
        max_products: Optional[int] = None,
        use_browser: bool = False,
        stop_event=None,
        progress_callback=None,
    ) -> List[Any]:
        parsed = urlparse(url)
        root = f"{parsed.scheme}://{parsed.netloc}"
        path = parsed.path

        # If direct product URL
        if "/products/" in path and not path.endswith("/products.json") and not path.endswith("/products"):
            return [url]

        # If collection URL, ALWAYS prefer the collection-scoped endpoint.
        #
        # Regression: `/collections/all` used to fall through to the root
        # `/products.json`. On some stores that endpoint serves cached prices
        # that do NOT match the storefront — Tehzeeb Libas reported 5100 for a
        # product whose page displayed 4250 (exactly 1.2x higher). The
        # collection endpoint mirrors what the customer actually sees, so it
        # is preferred for every collection, "all" included. Root
        # `/products.json` is kept only as a fallback.
        collection_match = re.search(r'/collections/([^/?#]+)', path)
        if collection_match:
            collection_handle = collection_match.group(1)
            api_endpoints = [
                f"{root}/collections/{collection_handle}/products.json",
                f"{root}/products.json",
            ]
            logger.info(f"Discovering Shopify products from collection: {collection_handle}")
        else:
            api_endpoints = [f"{root}/products.json"]
            logger.info(f"Discovering Shopify products from root: {root}")

        limit = 250
        discovered: List[Dict[str, Any]] = []

        for api_endpoint in api_endpoints:
            page_results = self._paginate_json(
                api_endpoint, max_products, stop_event, progress_callback, limit
            )
            if page_results:
                discovered = page_results
                break
            logger.warning(
                f"Shopify endpoint {api_endpoint} returned no products; trying fallback."
            )

        if discovered:
            return discovered

        # Explicit discovery failure — do NOT return the collection URL as a fake product
        logger.warning(
            f"Shopify discovery returned no products from {api_endpoints}. "
            "The products.json endpoint may be disabled or blocked."
        )
        return []

    def _paginate_json(
        self,
        api_endpoint: str,
        max_products: Optional[int],
        stop_event,
        progress_callback,
        limit: int,
    ) -> List[Dict[str, Any]]:
        """Walks ?page= of a Shopify JSON listing endpoint until exhausted."""
        results: List[Dict[str, Any]] = []
        page = 1

        while True:
            if stop_event is not None and stop_event.is_set():
                logger.warning("Shopify discovery cancelled by user")
                break
            data = fetch_json(api_endpoint, params={"page": page, "limit": limit})
            if not data or not isinstance(data, dict) or "products" not in data or not data["products"]:
                break
            
            batch = data["products"]
            results.extend(batch)
            logger.info(f"  Shopify Page {page}: Found {len(batch)} products (Total: {len(results)})")
            if progress_callback:
                try:
                    progress_callback({
                        "status": f"Discovering products (Shopify page {page}: {len(results)} found)...",
                        "discovered": len(results),
                    })
                except Exception:
                    pass

            if max_products and len(results) >= max_products:
                return results[:max_products]

            if len(batch) < limit:
                break
            page += 1

        return results

    def extract_product(
        self,
        url_or_raw: Any,
        source_url: str = "",
        use_browser: bool = False
    ) -> Optional[Dict[str, Any]]:
        # If passed raw dictionary from Shopify JSON API
        if isinstance(url_or_raw, dict) and "id" in url_or_raw:
            return self._parse_shopify_raw(url_or_raw, source_url)

        # If passed URL string
        if isinstance(url_or_raw, str):
            product_url = url_or_raw
            # Attempt to fetch /products/{handle}.json
            parsed = urlparse(product_url)
            root = f"{parsed.scheme}://{parsed.netloc}"
            handle_match = re.search(r'/products/([^/?#]+)', parsed.path)
            
            if handle_match:
                handle = handle_match.group(1)
                json_url = f"{root}/products/{handle}.json"
                data = fetch_json(json_url)
                if data and isinstance(data, dict) and "product" in data:
                    return self._parse_shopify_raw(data["product"], source_url or product_url, root=root)

            # Fallback to HTML extraction
            html = fetch_html(product_url)
            if html:
                from scraper.adapters.generic import GenericAdapter
                generic = GenericAdapter()
                return generic.extract_product(product_url, source_url=source_url, html_content=html)

        return None

    def _parse_shopify_raw(
        self,
        raw: Dict[str, Any],
        source_url: str = "",
        root: Optional[str] = None
    ) -> Dict[str, Any]:
        product_id = str(raw.get("id", ""))
        handle = raw.get("handle", "")
        title = (raw.get("title") or "").strip()
        vendor = (raw.get("vendor") or "").strip()
        product_type = (raw.get("product_type") or "").strip()
        body_html = raw.get("body_html", "") or ""
        clean_desc = clean_html_description(body_html)

        if root:
            product_url = f"{root}/products/{handle}" if handle else source_url
        elif source_url:
            parsed = urlparse(source_url)
            product_url = f"{parsed.scheme}://{parsed.netloc}/products/{handle}" if handle else source_url
        else:
            product_url = f"{config.BASE_URL}/products/{handle}" if handle else ""

        # Tags
        raw_tags = raw.get("tags", [])
        if isinstance(raw_tags, str):
            tags_list = [t.strip() for t in raw_tags.split(",") if t.strip()]
        else:
            tags_list = [str(t).strip() for t in raw_tags if str(t).strip()]
        tags_str = "|".join(tags_list)

        # Images
        raw_images = raw.get("images", [])
        if not raw_images and raw.get("image"):
            raw_images = [raw["image"]]
        main_img, add_imgs, all_imgs = process_images(raw_images, base_url=root or source_url)

        # Options map (Size, Color, Material)
        options = raw.get("options", [])
        size_opt_name = None
        color_opt_name = None
        for opt in options:
            opt_name = opt.get("name", "").lower()
            if "size" in opt_name:
                size_opt_name = f"option{opt.get('position', 1)}"
            elif "color" in opt_name or "colour" in opt_name:
                color_opt_name = f"option{opt.get('position', 2)}"

        # Variants processing
        raw_variants = raw.get("variants", [])
        sizes_set = set()
        colors_set = set()
        variant_dicts = []
        variant_summaries = []
        # Kept index-aligned with raw_variants (None/"" when missing) so the selected
        # variant's SKU, price and compare-at price always belong together.
        skus = []
        prices = []
        compare_prices = []
        any_in_stock = False
        # /products/{handle}.json omits `available`; stock is then unknown, not "In Stock".
        stock_known = any(v.get("available") is not None for v in raw_variants)
        currency_code = ""
        currency_source = "not_found"

        for v in raw_variants:
            v_id = str(v.get("id", ""))
            v_sku = str(v.get("sku") or "").strip()
            skus.append(v_sku)

            # Currency is provided explicitly by the Shopify API per variant
            v_currency = str(v.get("price_currency") or "").strip()
            if v_currency and not currency_code:
                currency_code = v_currency
                currency_source = "shopify_json.variants[].price_currency"
            v_title = str(v.get("title", "")).strip()
            v_price = normalize_price(v.get("price"))
            v_compare = normalize_price(v.get("compare_at_price"))
            v_avail = bool(v.get("available"))
            v_stock = ("In Stock" if v_avail else "Out of Stock") if v.get("available") is not None else ""

            prices.append(v_price)
            compare_prices.append(v_compare)
            if v_avail:
                any_in_stock = True

            v_size = ""
            if size_opt_name and v.get(size_opt_name):
                v_size = str(v.get(size_opt_name)).strip()
                sizes_set.add(v_size)
            elif v_title and v_title not in ("Default Title", "Default"):
                if v_title.upper() in ("S", "M", "L", "XL", "XXL", "SMALL", "MEDIUM", "LARGE", "2XL", "3XL"):
                    v_size = v_title.upper()
                    sizes_set.add(v_size)

            v_color = ""
            if color_opt_name and v.get(color_opt_name):
                v_color = str(v.get(color_opt_name)).strip()
                colors_set.add(v_color)

            v_img = ""
            if v.get("featured_image") and isinstance(v["featured_image"], dict):
                v_img = v["featured_image"].get("src", "")
            elif v.get("image_id"):
                for im in raw_images:
                    if isinstance(im, dict) and im.get("id") == v.get("image_id"):
                        v_img = im.get("src", "")
                        break

            v_data = {
                "variant_id": v_id,
                "variant_sku": v_sku,
                "variant_name": v_title,
                "variant_price": v_price,
                "variant_original_price": v_compare or "",
                "variant_color": v_color,
                "variant_size": v_size,
                "variant_availability": v_stock,
                "variant_image": v_img,
            }
            variant_dicts.append(v_data)
            variant_summaries.append(
                f"Size: {v_size or v_title} | Color: {v_color} | Price: {v_price} | SKU: {v_sku} | Stock: {v_stock or 'Unknown'}"
            )

        # Select active price & SKU, preferring the first in-stock variant
        in_stock_idx = 0
        for i, v in enumerate(raw_variants):
            if v.get("available"):
                in_stock_idx = i
                break

        # Currency fallback: product level, then a cached store-wide probe.
        # Never guess a currency — an empty value is honest, a wrong one is not.
        if not currency_code:
            product_currency = str(raw.get("price_currency") or raw.get("currency") or "").strip()
            if product_currency:
                currency_code = product_currency
                currency_source = "shopify_json.price_currency"
        if not currency_code:
            root_for_currency = root or (
                f"{urlparse(source_url or product_url).scheme}://{urlparse(source_url or product_url).netloc}"
                if (source_url or product_url) else ""
            )
            probed = self._get_store_currency(root_for_currency)
            if probed:
                currency_code = probed
                currency_source = "storefront.Shopify.currency.active"

        primary_sku = skus[in_stock_idx] if skus else ""
        active_price = prices[in_stock_idx] if prices and prices[in_stock_idx] is not None else ""

        # Check compare_at_price: genuine original/strike-through price if higher than active_price
        raw_compare = compare_prices[in_stock_idx] if compare_prices else None
        
        if raw_compare and active_price and raw_compare > active_price:
            original_price = raw_compare
            sale_price = active_price
            discount_pct = calculate_discount_percentage(original_price, sale_price)
            compare_at_val = raw_compare
        else:
            # Not on sale: missing compare-at values remain missing (NEVER fabricate original_price from active_price)
            original_price = ""
            sale_price = ""
            discount_pct = ""
            compare_at_val = ""

        # Provenance: note variant index and whether variant prices vary
        unique_prices = {p for p in prices if p is not None}
        if len(unique_prices) > 1:
            price_src = f"shopify_json.variants[{in_stock_idx}].price (varies: min={min(unique_prices)}, max={max(unique_prices)})"
        else:
            price_src = f"shopify_json.variants[{in_stock_idx}].price"

        sizes_str = "|".join(sorted(list(sizes_set)))
        colors_str = "|".join(sorted(list(colors_set)))
        material, pieces = extract_material_and_pieces(clean_desc + " " + title, tags_list)

        # Availability from actual variant data
        availability = ("In Stock" if any_in_stock else "Out of Stock") if stock_known else ""
        stock_status = availability

        product_dict = {
            "source_url": source_url or product_url,
            "product_id": product_id,
            "sku": primary_sku,
            "product_name": title,
            "title": title,
            "description": clean_desc,
            "brand": vendor,
            "vendor": vendor,
            "category": product_type or "",
            "subcategory": pieces or "",
            "product_type": product_type,
            "tags": tags_str,
            "product_url": product_url,
            "price": active_price,
            "sale_price": sale_price,
            "original_price": original_price,
            "list_price": original_price,
            "compare_at_price": compare_at_val,
            "discount_percentage": discount_pct,
            "currency": currency_code,
            "availability": availability,
            "stock_status": stock_status,
            "colors": colors_str,
            "sizes": sizes_str,
            "material": material,
            "fabric": material,
            "variants": variant_dicts,
            "variant_count": len(variant_dicts),
            "main_image": main_img,
            "image_url": main_img,
            "additional_images": add_imgs,
            "all_images": all_imgs,
            # Provenance
            "price_source": price_src,
            "title_source": "shopify_json.title",
            "image_source": "shopify_json.images[0].src",
            "sku_source": f"shopify_json.variants[{in_stock_idx}].sku" if primary_sku else "not_found",
            "currency_source": currency_source,
            "description_source": "shopify_json.body_html",
            "availability_source": "shopify_json.variants[].available" if stock_known else "not_found",
            "category_source": "shopify_json.product_type",
            "variants_source": "shopify_json.variants",
        }
        return normalize_universal_product(product_dict, source_url=source_url or product_url)
