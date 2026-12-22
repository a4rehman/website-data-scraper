import html as html_lib
import json
from typing import List, Dict, Any, Optional
from urllib.parse import urlparse, urljoin, parse_qs
from bs4 import BeautifulSoup
import config
from scraper.adapters.base import ProductAdapter
from scraper.cleaners import (
    normalize_universal_product,
    normalize_price,
    process_images,
    clean_html_description
)
from scraper.utils import fetch_json, fetch_html, logger

STORE_API_PAGE_SIZE = 100


def _as_list(data: Any) -> List[Any]:
    """fetch_json() wraps top-level JSON arrays as {"items": [...]}; unwrap them."""
    if isinstance(data, dict):
        data = data.get("items")
    return data if isinstance(data, list) else []


def _from_minor_units(value: Any, minor_unit: Any) -> Optional[float]:
    """
    Converts a Store API amount to a real price. The API always sends integers in the
    currency's minor unit ("999" is 9.99 with 2 decimals, "5999" is 5999 with 0).
    """
    amount = normalize_price(value)
    if amount is None:
        return None
    try:
        decimals = int(minor_unit)
    except (TypeError, ValueError):
        decimals = 2
    return round(amount / (10 ** decimals), decimals) if decimals > 0 else amount


class WooCommerceAdapter(ProductAdapter):
    name: str = "WooCommerce"

    def can_handle(self, url: str, html: Optional[str] = None) -> bool:
        if html:
            if "woocommerce" in html.lower() or "wc-block" in html or "wp-content/plugins/woocommerce" in html:
                return True
        if "/wp-json/wc/" in url or "/product-category/" in url:
            return True
        return False

    def analyze_url(self, url: str, html: Optional[str] = None) -> Dict[str, Any]:
        parsed = urlparse(url)
        path = parsed.path.lower()

        if "/product/" in path:
            page_type = "Product"
        elif "/product-category/" in path or "/shop" in path:
            page_type = "Category / Listing"
        else:
            page_type = "Store Page"

        return {
            "domain": parsed.netloc.replace("www.", ""),
            "platform": "WooCommerce",
            "page_type": page_type,
            "requires_js": False,
            "has_jsonld": True,
            "public_api_available": True,
            "extraction_method": "WooCommerce REST Store API & Semantic HTML"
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

        # If single product URL
        if "/product/" in parsed.path:
            return [url]

        # Try WooCommerce Store API endpoint first, scoped to the category/search
        # the user asked for. None means the scope could not be resolved, in which
        # case the page itself is crawled instead of returning the whole store.
        filters = self._store_api_filters(root, url)
        if filters is not None:
            products = self._fetch_store_api(root, filters, max_products, stop_event, progress_callback)
            if products:
                return products

        # Fallback to HTML crawling of product links
        html = fetch_html(url)
        if not html:
            logger.warning(f"WooCommerce discovery failed: no Store API data and no HTML from {url}")
            return []

        soup = BeautifulSoup(html, "html.parser")
        product_links = set()
        
        # Look for standard WooCommerce product loop links
        for a in soup.select("ul.products li.product a.woocommerce-LoopProduct-link, .product a[href*='/product/']"):
            href = a.get("href")
            if href:
                product_links.add(urljoin(url, href))

        if product_links:
            logger.info(f"Discovered {len(product_links)} products from WooCommerce HTML")
            res = list(product_links)
            return res[:max_products] if max_products else res

        # Explicit discovery failure — never return the category URL as a fake product
        logger.warning(f"WooCommerce discovery found no product links on {url}")
        return []

    def _store_api_filters(self, root: str, url: str) -> Optional[Dict[str, Any]]:
        """Maps a storefront URL to Store API filters; None when it can't be mapped."""
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        if query.get("s"):
            return {"search": query["s"][0]}
        segments = [s for s in parsed.path.split("/") if s]
        if "product-tag" in segments:
            return None
        if "product-category" not in segments:
            return {}

        # /product-category/parent/child/page/2/ -> "child"
        slugs = segments[segments.index("product-category") + 1:]
        if "page" in slugs:
            slugs = slugs[:slugs.index("page")]
        if not slugs:
            return {}
        endpoint = f"{root}/wp-json/wc/store/v1/products/categories"
        for page in range(1, config.MAX_PAGES_PER_JOB + 1):
            batch = _as_list(fetch_json(endpoint, params={"per_page": STORE_API_PAGE_SIZE, "page": page}))
            for category in batch:
                if isinstance(category, dict) and category.get("slug") == slugs[-1]:
                    return {"category": category.get("id")}
            if len(batch) < STORE_API_PAGE_SIZE:
                break
        logger.warning(f"WooCommerce category '{slugs[-1]}' not found in Store API; crawling the page instead")
        return None

    def _fetch_store_api(
        self,
        root: str,
        filters: Dict[str, Any],
        max_products: Optional[int],
        stop_event,
        progress_callback,
    ) -> List[Dict[str, Any]]:
        """Walks the paginated Store API product listing."""
        results: List[Dict[str, Any]] = []
        for page in range(1, config.MAX_PAGES_PER_JOB + 1):
            if stop_event is not None and stop_event.is_set():
                break
            batch = _as_list(fetch_json(
                f"{root}/wp-json/wc/store/v1/products",
                params={**filters, "per_page": STORE_API_PAGE_SIZE, "page": page},
            ))
            results.extend(p for p in batch if isinstance(p, dict))
            if progress_callback and batch:
                progress_callback({
                    "message": f"Discovering products (WooCommerce page {page}: {len(results)} found)...",
                    "discovered": len(results),
                })
            if len(batch) < STORE_API_PAGE_SIZE or (max_products and len(results) >= max_products):
                break
        if results:
            logger.info(f"Discovered {len(results)} products from WooCommerce Store API")
        return results[:max_products] if max_products else results

    def extract_product(
        self,
        url_or_raw: Any,
        source_url: str = "",
        use_browser: bool = False
    ) -> Optional[Dict[str, Any]]:
        # If passed raw dict from Store API
        if isinstance(url_or_raw, dict) and "id" in url_or_raw:
            return self._parse_wc_store_api(url_or_raw, source_url)

        # If passed URL string
        if isinstance(url_or_raw, str):
            product_url = url_or_raw
            html = fetch_html(product_url)
            if not html:
                return None
            return self._parse_wc_html(html, product_url)

        return None

    def _parse_wc_store_api(self, raw: Dict[str, Any], source_url: str) -> Dict[str, Any]:
        product_id = str(raw.get("id", ""))
        name = html_lib.unescape(raw.get("name") or "")
        sku = raw.get("sku", "")
        desc = clean_html_description(raw.get("description", "") or raw.get("short_description", ""))
        permalink = raw.get("permalink", source_url)

        # Prices
        prices = raw.get("prices") or {}
        price_val = prices.get("price")
        regular_val = prices.get("regular_price")
        minor_unit = prices.get("currency_minor_unit", 2)
        currency = prices.get("currency_code", "")

        norm_price = _from_minor_units(price_val, minor_unit)
        norm_orig = _from_minor_units(regular_val, minor_unit)

        # Images
        raw_imgs = raw.get("images", [])
        main_img, add_imgs, all_imgs = process_images(raw_imgs, base_url=permalink)

        # Categories
        categories = [html_lib.unescape(c.get("name", "")) for c in raw.get("categories", []) if c.get("name")]
        cat_str = " > ".join(categories) if categories else ""

        # Attributes (Sizes, Colors, Specs)
        attributes = raw.get("attributes", [])
        colors = []
        sizes = []
        specs = {}
        for attr in attributes:
            attr_name = attr.get("name", "").lower()
            terms = [t.get("name", "") for t in attr.get("terms", [])]
            specs[attr.get("name", "")] = ", ".join(terms)
            if "color" in attr_name or "colour" in attr_name:
                colors.extend(terms)
            elif "size" in attr_name:
                sizes.extend(terms)

        # Variations
        variations = raw.get("variations", [])
        var_dicts = []
        for v in variations:
            v_id = str(v.get("id", ""))
            v_sku = str(v.get("sku", ""))
            v_stock = v.get("is_in_stock")
            v_data = {
                "variant_id": v_id,
                "variant_sku": v_sku,
                "variant_name": " / ".join(
                    str(a.get("value") or "") for a in (v.get("attributes") or [])
                    if isinstance(a, dict) and a.get("value")
                ),
                # The Store API lists variation ids and attributes only; leave price
                # and stock empty when absent rather than guessing.
                "variant_price": _from_minor_units(v.get("price"), minor_unit),
                "variant_availability": "" if v_stock is None else ("In Stock" if v_stock else "Out of Stock"),
            }
            var_dicts.append(v_data)

        # Availability from actual data
        is_in_stock = raw.get("is_in_stock")
        availability = "" if is_in_stock is None else ("In Stock" if is_in_stock else "Out of Stock")
        stock_status = availability

        item = {
            "source_url": source_url or permalink,
            "product_id": product_id,
            "sku": sku,
            "product_name": name,
            "title": name,
            "description": desc,
            "brand": raw.get("brand", ""),
            "category": cat_str,
            "product_url": permalink,
            "price": norm_price if norm_price is not None else "",
            "original_price": norm_orig if (norm_orig and norm_price and norm_orig > norm_price) else "",
            "compare_at_price": norm_orig if (norm_orig and norm_price and norm_orig > norm_price) else "",
            "currency": currency,
            "availability": availability,
            "stock_status": stock_status,
            "colors": "|".join(colors),
            "sizes": "|".join(sizes),
            "variants": var_dicts,
            "variant_count": len(var_dicts),
            "main_image": main_img,
            "image_url": main_img,
            "additional_images": add_imgs,
            "all_images": all_imgs,
            "specifications": specs,
            # Provenance
            "price_source": "wc_store_api.prices.price",
            "title_source": "wc_store_api.name",
            "image_source": "wc_store_api.images[0].src",
            "sku_source": "wc_store_api.sku" if sku else "not_found",
            "description_source": "wc_store_api.description",
            "availability_source": "wc_store_api.is_in_stock",
            "category_source": "wc_store_api.categories",
            "variants_source": "wc_store_api.variations",
        }
        return normalize_universal_product(item, source_url=source_url or permalink)

    def _parse_wc_html(self, html: str, url: str) -> Dict[str, Any]:
        soup = BeautifulSoup(html, "html.parser")

        # 1. Try JSON-LD first
        from scraper.adapters.generic import GenericAdapter
        generic = GenericAdapter()
        jsonld_res = generic._try_jsonld_single(soup, url)
        if jsonld_res:
            return jsonld_res

        # 2. Heuristic WooCommerce HTML parsing
        title_el = soup.select_one("h1.product_title, h1.entry-title")
        title = title_el.get_text(strip=True) if title_el else ""

        # On sale items render <del>regular</del> <ins>sale</ins>: the first amount is
        # the old price, so the <ins> amount must win.
        price_box = soup.select_one(".summary .price, .price")
        sale_el = price_box.select_one("ins") if price_box else None
        regular_el = price_box.select_one("del") if sale_el else None
        price_el = sale_el or (
            (price_box.select_one(".woocommerce-Price-amount") or price_box) if price_box else None
        )
        price_str = price_el.get_text(strip=True) if price_el else ""
        regular_str = regular_el.get_text(strip=True) if regular_el else ""

        sku_el = soup.select_one(".sku_wrapper .sku")
        sku = sku_el.get_text(strip=True) if sku_el else ""

        desc_el = soup.select_one(".woocommerce-product-details__short-description, #tab-description")
        desc = clean_html_description(str(desc_el)) if desc_el else ""

        # Category breadcrumbs
        cat_links = [a.get_text(strip=True) for a in soup.select(".woocommerce-breadcrumb a, .posted_in a")]
        cat_str = " > ".join(cat_links[1:]) if len(cat_links) > 1 else (cat_links[0] if cat_links else "")

        # Images
        img_els = soup.select(".woocommerce-product-gallery img, .wp-post-image")
        imgs = [img.get("src") or img.get("data-src") for img in img_els if img.get("src") or img.get("data-src")]
        main_img, add_imgs, all_imgs = process_images(imgs, base_url=url)

        # Variations
        variations_form = soup.select_one("form.variations_form")
        var_dicts = []
        if variations_form and variations_form.get("data-product_variations"):
            try:
                raw_vars = json.loads(variations_form["data-product_variations"])
                for v in raw_vars:
                    var_dicts.append({
                        "variant_id": str(v.get("variation_id", "")),
                        "variant_sku": str(v.get("sku", "")),
                        "variant_price": v.get("display_price", ""),
                        "variant_availability": "In Stock" if v.get("is_in_stock") else "Out of Stock",
                        "variant_image": (v.get("image") or {}).get("src", ""),
                    })
            except Exception:
                pass

        # Determine availability from stock indicator
        stock_el = soup.select_one(".stock.in-stock, .stock.out-of-stock, .availability")
        availability = ""
        if stock_el:
            stock_text = stock_el.get_text(strip=True).lower()
            out = "out of stock" in stock_text or "out-of-stock" in stock_el.get("class", [])
            availability = "Out of Stock" if out else "In Stock"
        stock_status = availability

        item = {
            "source_url": url,
            "product_id": sku or "",
            "sku": sku,
            "product_name": title,
            "title": title,
            "description": desc,
            "category": cat_str,
            "product_url": url,
            "price": price_str,
            "original_price": regular_str,
            "availability": availability,
            "stock_status": stock_status,
            "variants": var_dicts,
            "variant_count": len(var_dicts),
            "main_image": main_img,
            "image_url": main_img,
            "additional_images": add_imgs,
            "all_images": all_imgs,
            # Provenance
            "price_source": "html.price",
            "title_source": "html.h1.product_title",
            "image_source": "html.woocommerce-product-gallery",
            "sku_source": "html.sku_wrapper" if sku else "not_found",
            "description_source": "html.woocommerce-product-details__short-description",
            "availability_source": "html.stock" if stock_el else "not_found",
            "category_source": "html.breadcrumb" if cat_links else "not_found",
            "variants_source": "html.variations_form" if var_dicts else "not_found",
        }
        return normalize_universal_product(item, source_url=url)
