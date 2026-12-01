import asyncio
import logging
import random
import re
import time
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

import httpx

from app.config import settings
from app.mock_data import MOCK_RECIPES, MOCK_SIDES, generate_recipe_svg
from app.pantry import pantry_manager
from app.shuffle_cooldown import ShuffleCooldownTracker
from app.taxonomy import (
    _cooldown_fallback_weights,
    _pick_weighted_without_replacement,
    extract_recipe_taxonomy,
    is_dinner_recipe,
    is_side_recipe,
    select_balanced_recipes,
    select_side_recipes,
)
from app.url_helper import extract_url_from_text, fetch_recipe_url_info, clean_domain

logger = logging.getLogger("mealie_client")


def format_recipe_time(recipe: Dict[str, Any]) -> str:
    """Format totalTime, prepTime, or performTime into a user-friendly display string."""
    raw_time = (
        recipe.get("totalTime")
        or recipe.get("prepTime")
        or recipe.get("performTime")
    )
    if not raw_time:
        return "30 mins"

    raw_str = str(raw_time).strip()
    if raw_str.startswith("PT"):
        hours = re.search(r"(\d+)H", raw_str)
        mins = re.search(r"(\d+)M", raw_str)
        parts = []
        if hours:
            h = hours.group(1)
            parts.append(f"{h} hr" if h == "1" else f"{h} hrs")
        if mins:
            parts.append(f"{mins.group(1)} mins")
        if parts:
            return " ".join(parts)

    # If it's pure numbers, assume minutes
    if raw_str.isdigit():
        return f"{raw_str} mins"

    return raw_str


class MealieClient:
    def __init__(self):
        self.base_url = settings.mealie_base_url
        self.token = settings.mealie_api_token
        self.mock_mode = settings.mock_mode or not settings.is_configured
        self._cached_today_plan: Optional[Dict[str, Any]] = None
        self._cached_date_plans: Dict[str, Dict[str, Any]] = {}
        self._recipe_cache: Dict[str, Dict[str, Any]] = {}
        self._cached_all_recipes: Optional[List[Dict[str, Any]]] = None
        self._cached_all_recipes_time: float = 0.0
        self._recipes_cache_ttl: float = 900.0  # 15 minutes TTL
        self.shuffle_cooldown = ShuffleCooldownTracker(
            cooldown_seconds=settings.shuffle_cooldown_minutes * 60,
        )

    def penalize_shuffled_recipes(self, recipe_ids: Optional[List[str]]) -> None:
        """Record recipe IDs shuffled away so they are penalized during the cooldown window."""
        if recipe_ids:
            self.shuffle_cooldown.record_shuffled(recipe_ids)

    def clear_shuffle_cooldown(self) -> None:
        """Reset all active shuffle cooldown penalties."""
        self.shuffle_cooldown.clear()

    def invalidate_recipes_cache(self) -> None:
        """Invalidate the cached list of cookbook recipes."""
        self._cached_all_recipes = None
        self._cached_all_recipes_time = 0.0

    @property
    def headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        }

    async def delete_mealplan_entry(
        self,
        entry_id: Any,
        client: Optional[httpx.AsyncClient] = None,
    ) -> bool:
        """Delete a meal plan entry by ID from Mealie."""
        if self.mock_mode or entry_id is None or entry_id == "":
            return True

        del_endpoints = [
            f"{self.base_url}/api/households/mealplans/{entry_id}",
            f"{self.base_url}/api/groups/mealplans/{entry_id}",
        ]

        async def _attempt_delete(active_client: httpx.AsyncClient) -> bool:
            for url in del_endpoints:
                try:
                    resp = await active_client.delete(url, headers=self.headers)
                    if resp.status_code in (200, 204):
                        logger.info(f"Deleted meal plan entry {entry_id} via {url}")
                        return True
                    if resp.status_code != 404:
                        logger.warning(
                            f"Failed to delete meal plan entry {entry_id} at {url}: "
                            f"HTTP {resp.status_code}"
                        )
                except Exception as e:
                    logger.warning(f"Error deleting entry {entry_id} at {url}: {e}")
            return False

        if client is not None:
            return await _attempt_delete(client)

        async with httpx.AsyncClient(timeout=6.0, follow_redirects=True) as temp_client:
            return await _attempt_delete(temp_client)

    async def _parse_dinner_entries(
        self,
        dinner_entries: List[Dict[str, Any]],
        target_date_str: str,
        client: Optional[httpx.AsyncClient] = None,
    ) -> Optional[Dict[str, Any]]:
        """Parse raw dinner entries from Mealie into a structured dinner plan dict."""
        if not dinner_entries:
            return None

        # Classify entries into main and side
        main_entry = None
        side_entry = None
        for ent in dinner_entries:
            t_text = str(ent.get("title") or ent.get("text") or "").lower()
            rec = ent.get("recipe")
            rec_c = ""
            if rec and isinstance(rec, dict):
                cats = rec.get("recipeCategory")
                if isinstance(cats, list):
                    rec_c = " ".join(
                        (c.get("name", "") if isinstance(c, dict) else str(c)) for c in cats
                    ).lower()
                elif cats:
                    rec_c = str(cats).lower()
            if t_text.startswith("side:") or "side" in rec_c or "side" in t_text:
                if not side_entry:
                    side_entry = ent
                    continue
            if not main_entry:
                main_entry = ent
            elif not side_entry:
                side_entry = ent

        if not main_entry and dinner_entries:
            main_entry = dinner_entries[0]

        is_today = (target_date_str == date.today().isoformat())
        dish_name = "Tonight's Recipe" if is_today else "Planned Recipe"
        total_time = None
        recipe_slug = None
        is_custom = False
        emoji = "🥘"
        external_url = None
        source_domain = None

        if main_entry:
            recipe_obj = main_entry.get("recipe")
            title = main_entry.get("title") or main_entry.get("text")
            recipe_id = main_entry.get("recipeId")

            if recipe_obj and isinstance(recipe_obj, dict):
                dish_name = recipe_obj.get("name", dish_name)
                total_time = format_recipe_time(recipe_obj)
                recipe_slug = recipe_obj.get("slug")
                emoji = "🥘"
            elif title:
                dish_name = title
                is_custom = True
                note_text = main_entry.get("text") or ""
                found_url = extract_url_from_text(note_text) or extract_url_from_text(title)
                external_url = found_url
                source_domain = clean_domain(found_url) if found_url else None
                emoji = "🌐" if external_url else "🍜"
            elif recipe_id:
                dish_name = "Tonight's Dinner" if is_today else "Planned Dinner"
                emoji = "🍽️"
                if client:
                    try:
                        r_res = await client.get(
                            f"{self.base_url}/api/recipes/{recipe_id}",
                            headers=self.headers,
                        )
                        if r_res.status_code == 200:
                            rd = r_res.json()
                            dish_name = rd.get("name", dish_name)
                            total_time = format_recipe_time(rd)
                            recipe_slug = rd.get("slug")
                    except Exception:
                        pass

        # Parse side entry (if any)
        side_name = None
        side_time = None
        side_slug = None
        side_emoji = None
        side_external_url = None
        side_source_domain = None
        side_is_custom = False

        if side_entry:
            s_recipe_obj = side_entry.get("recipe")
            s_title = side_entry.get("title") or side_entry.get("text")
            s_recipe_id = side_entry.get("recipeId")

            if s_recipe_obj and isinstance(s_recipe_obj, dict):
                side_name = s_recipe_obj.get("name", "Side Dish")
                side_time = format_recipe_time(s_recipe_obj)
                side_slug = s_recipe_obj.get("slug")
                side_emoji = "🥗"
            elif s_title:
                s_text = side_entry.get("text") or ""
                s_url = extract_url_from_text(s_text) or extract_url_from_text(s_title)
                side_name = re.sub(r"^side:\s*", "", s_title, flags=re.IGNORECASE)
                side_is_custom = True
                side_external_url = s_url
                side_source_domain = clean_domain(s_url) if s_url else None
                side_emoji = "🌐" if s_url else "🥗"
            elif s_recipe_id:
                side_name = "Side Dish"
                side_emoji = "🥗"
                if client:
                    try:
                        r_res = await client.get(
                            f"{self.base_url}/api/recipes/{s_recipe_id}",
                            headers=self.headers,
                        )
                        if r_res.status_code == 200:
                            rd = r_res.json()
                            side_name = rd.get("name", side_name)
                            side_time = format_recipe_time(rd)
                            side_slug = rd.get("slug")
                    except Exception:
                        pass

        return {
            "date": target_date_str,
            "dish_name": dish_name,
            "total_time": total_time,
            "recipe_slug": recipe_slug,
            "is_custom": is_custom,
            "external_url": external_url,
            "source_domain": source_domain,
            "emoji": emoji,
            "side_name": side_name,
            "side_time": side_time,
            "side_slug": side_slug,
            "side_emoji": side_emoji,
            "side_external_url": side_external_url,
            "side_source_domain": side_source_domain,
            "side_is_custom": side_is_custom,
        }

    async def clear_date_dinner_entries(self, target_date_str: Optional[str] = None) -> int:
        """Find and remove all existing dinner entries for target date from Mealie."""
        if not target_date_str:
            target_date_str = date.today().isoformat()
        today_str = date.today().isoformat()

        if self.mock_mode:
            removed = self._cached_date_plans.pop(target_date_str, None) is not None
            if target_date_str == today_str and self._cached_today_plan is not None:
                self._cached_today_plan = None
                removed = True
            return 1 if removed else 0

        endpoints = [
            f"{self.base_url}/api/households/mealplans?start_date={target_date_str}&end_date={target_date_str}&perPage=100",
            f"{self.base_url}/api/groups/mealplans?start_date={target_date_str}&end_date={target_date_str}&perPage=100",
        ]
        if target_date_str == today_str:
            endpoints.insert(1, f"{self.base_url}/api/households/mealplans/today")
            endpoints.append(f"{self.base_url}/api/groups/mealplans/today")

        queried_successfully = False
        entries_to_delete: List[Any] = []
        deleted_count = 0
        failed_ids: List[Any] = []

        async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
            for url in endpoints:
                try:
                    resp = await client.get(url, headers=self.headers)
                    if resp.status_code == 200:
                        if "json" not in resp.headers.get("content-type", "").lower():
                            continue
                        queried_successfully = True
                        data = resp.json()
                        items: List[Dict[str, Any]] = []
                        if isinstance(data, dict):
                            if "items" in data:
                                items = data["items"] or []
                            elif "date" in data or "id" in data:
                                items = [data]
                        elif isinstance(data, list):
                            items = data

                        for it in items:
                            if (
                                isinstance(it, dict)
                                and str(it.get("date", ""))[:10] == target_date_str
                                and str(it.get("entryType", "")).lower() in ("dinner", "")
                                and it.get("id") is not None
                            ):
                                entries_to_delete.append(it["id"])
                        if entries_to_delete:
                            break
                except Exception as e:
                    logger.debug(f"Error querying meal plans for clear at {url}: {e}")

            if not queried_successfully:
                raise RuntimeError(
                    f"Could not reach Mealie to remove meal plan for {target_date_str}"
                )

            unique_ids = list(dict.fromkeys(entries_to_delete))
            for eid in unique_ids:
                if await self.delete_mealplan_entry(eid, client=client):
                    deleted_count += 1
                else:
                    failed_ids.append(eid)

        if failed_ids:
            raise RuntimeError(
                f"Failed to delete {len(failed_ids)} meal plan entry(ies) from Mealie for {target_date_str}"
            )

        self._cached_date_plans.pop(target_date_str, None)
        if target_date_str == today_str:
            self._cached_today_plan = None

        return deleted_count

    clear_today_dinner_entries = clear_date_dinner_entries

    async def reset_date_plan(self, target_date_str: Optional[str] = None) -> int:
        """Reset and remove dinner for target date from Mealie and clear cache on success."""
        return await self.clear_date_dinner_entries(target_date_str)

    reset_today_plan = reset_date_plan

    async def get_date_plan(self, target_date_str: str) -> Optional[Dict[str, Any]]:
        """Fetch scheduled dinner for a specific date from Mealie or cache."""
        today_str = date.today().isoformat()
        if self.mock_mode:
            if target_date_str in self._cached_date_plans:
                return self._cached_date_plans[target_date_str]
            if target_date_str == today_str and self._cached_today_plan:
                return self._cached_today_plan
            return None

        queried_successfully = False
        endpoints = [
            f"{self.base_url}/api/households/mealplans?start_date={target_date_str}&end_date={target_date_str}&perPage=100",
            f"{self.base_url}/api/groups/mealplans?start_date={target_date_str}&end_date={target_date_str}&perPage=100",
        ]
        if target_date_str == today_str:
            endpoints.insert(1, f"{self.base_url}/api/households/mealplans/today")
            endpoints.append(f"{self.base_url}/api/groups/mealplans/today")

        async with httpx.AsyncClient(timeout=6.0, follow_redirects=True) as client:
            for url in endpoints:
                try:
                    resp = await client.get(url, headers=self.headers)
                    if resp.status_code == 200:
                        if "json" not in resp.headers.get("content-type", "").lower():
                            continue
                        queried_successfully = True
                        data = resp.json()
                        items = []
                        if isinstance(data, dict):
                            if "items" in data:
                                items = data["items"]
                            elif "date" in data:
                                items = [data]
                        elif isinstance(data, list):
                            items = data

                        dinner_entries = [
                            it
                            for it in items
                            if str(it.get("date")) == target_date_str
                            and str(it.get("entryType", "")).lower() == "dinner"
                        ]
                        if not dinner_entries and items:
                            dinner_entries = [
                                it for it in items if str(it.get("date")) == target_date_str
                            ]

                        if dinner_entries:
                            plan = await self._parse_dinner_entries(dinner_entries, target_date_str, client=client)
                            if plan:
                                self._cached_date_plans[target_date_str] = plan
                                if target_date_str == today_str:
                                    self._cached_today_plan = plan
                                return plan
                except Exception as e:
                    logger.debug(f"Error checking meal plan at {url}: {e}")
                    continue

        if queried_successfully:
            self._cached_date_plans.pop(target_date_str, None)
            if target_date_str == today_str:
                self._cached_today_plan = None
            return None

        # Fallback to cache if Mealie was completely unreachable
        if target_date_str in self._cached_date_plans:
            return self._cached_date_plans[target_date_str]
        if target_date_str == today_str and self._cached_today_plan:
            return self._cached_today_plan
        return None

    async def get_today_plan(self) -> Optional[Dict[str, Any]]:
        """Fetch today's already scheduled dinner from Mealie or cache."""
        return await self.get_date_plan(date.today().isoformat())

    async def get_week_plan(
        self,
        start_date_str: Optional[str] = None,
        days: int = 7,
    ) -> List[Dict[str, Any]]:
        """Fetch meal plan entries for a rolling range of days starting from start_date_str."""
        if not start_date_str:
            start_date = date.today()
        else:
            try:
                start_date = date.fromisoformat(start_date_str)
            except ValueError:
                start_date = date.today()

        date_list = [start_date + timedelta(days=i) for i in range(days)]
        start_iso = date_list[0].isoformat()
        end_iso = date_list[-1].isoformat()
        today_iso = date.today().isoformat()

        if self.mock_mode:
            results = []
            for d in date_list:
                d_str = d.isoformat()
                p = self._cached_date_plans.get(d_str)
                if not p and d_str == today_iso and self._cached_today_plan:
                    p = self._cached_today_plan
                results.append({
                    "date": d_str,
                    "day_name": d.strftime("%A"),
                    "day_short": d.strftime("%a"),
                    "day_num": str(d.day),
                    "month_short": d.strftime("%b"),
                    "is_today": (d_str == today_iso),
                    "has_plan": bool(p),
                    "plan": p,
                })
            return results

        endpoints = [
            f"{self.base_url}/api/households/mealplans?start_date={start_iso}&end_date={end_iso}&perPage=100",
            f"{self.base_url}/api/groups/mealplans?start_date={start_iso}&end_date={end_iso}&perPage=100",
        ]
        items_by_date: Dict[str, List[Dict[str, Any]]] = {d.isoformat(): [] for d in date_list}

        async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
            for url in endpoints:
                try:
                    resp = await client.get(url, headers=self.headers)
                    if resp.status_code == 200:
                        if "json" not in resp.headers.get("content-type", "").lower():
                            continue
                        data = resp.json()
                        items = (
                            data.get("items", [])
                            if isinstance(data, dict)
                            else (data if isinstance(data, list) else [])
                        )
                        for it in items:
                            d_str = str(it.get("date", ""))
                            if d_str in items_by_date:
                                e_type = str(it.get("entryType", "")).lower()
                                if e_type == "dinner" or not e_type:
                                    items_by_date[d_str].append(it)
                        break
                except Exception as e:
                    logger.debug(f"Error querying week meal plans at {url}: {e}")

            results = []
            for d in date_list:
                d_str = d.isoformat()
                day_entries = items_by_date.get(d_str, [])
                plan = await self._parse_dinner_entries(day_entries, d_str, client=client)
                if plan:
                    self._cached_date_plans[d_str] = plan
                else:
                    self._cached_date_plans.pop(d_str, None)

                if d_str == today_iso:
                    self._cached_today_plan = plan

                results.append({
                    "date": d_str,
                    "day_name": d.strftime("%A"),
                    "day_short": d.strftime("%a"),
                    "day_num": str(d.day),
                    "month_short": d.strftime("%b"),
                    "is_today": (d_str == today_iso),
                    "has_plan": bool(plan),
                    "plan": plan,
                })
            return results

    async def add_to_shopping_list(self, item_name: str, note: Optional[str] = None) -> Dict[str, Any]:
        """Add an item (e.g. missing ingredient) to Mealie's shopping list."""
        if self.mock_mode:
            logger.info(f"[Mock Mode] Added '{item_name}' to shopping list.")
            return {
                "status": "success",
                "message": f"Added '{item_name}' to shopping list (Mock mode)",
                "item_name": item_name,
            }

        endpoints = [
            f"{self.base_url}/api/households/shopping/items",
            f"{self.base_url}/api/groups/shopping/items",
        ]
        payload = {
            "note": f"{item_name}" + (f" ({note})" if note else ""),
            "checked": False,
        }
        async with httpx.AsyncClient(timeout=6.0, follow_redirects=True) as client:
            for url in endpoints:
                try:
                    resp = await client.post(url, headers=self.headers, json=payload)
                    if resp.status_code in (200, 201):
                        logger.info(f"Successfully added '{item_name}' to Mealie shopping list via {url}")
                        return {
                            "status": "success",
                            "message": f"Added '{item_name}' to shopping list",
                            "item": resp.json() if resp.text else None,
                        }
                except Exception as e:
                    logger.debug(f"Error posting to shopping list at {url}: {e}")

        return {
            "status": "error",
            "message": f"Could not add '{item_name}' to Mealie shopping list",
        }

    async def check_connection(self) -> Dict[str, Any]:
        """Test live Mealie connectivity and return diagnostic info."""
        if self.mock_mode:
            return {
                "connected": False,
                "mock_mode": True,
                "message": "App is running in Mock Mode (either MOCK_MODE=true or MEALIE credentials not set).",
                "base_url": self.base_url or "(none)",
                "recipe_count": 0,
                "food_count": 0,
            }

        async with httpx.AsyncClient(timeout=6.0, follow_redirects=True) as client:
            try:
                # 1. Test recipes endpoint
                r_resp = await client.get(f"{self.base_url}/api/recipes?perPage=1", headers=self.headers)
                if r_resp.status_code != 200:
                    return {
                        "connected": False,
                        "mock_mode": False,
                        "status_code": r_resp.status_code,
                        "message": f"Mealie returned HTTP {r_resp.status_code} at /api/recipes. Check your MEALIE_API_TOKEN.",
                        "base_url": self.base_url,
                    }

                r_data = r_resp.json()
                total_recipes = r_data.get("total", 0) if isinstance(r_data, dict) else len(r_data)

                # 2. Test foods endpoint
                f_resp = await client.get(f"{self.base_url}/api/foods?perPage=1", headers=self.headers)
                total_foods = 0
                if f_resp.status_code == 200:
                    f_data = f_resp.json()
                    total_foods = f_data.get("total", 0) if isinstance(f_data, dict) else len(f_data)

                return {
                    "connected": True,
                    "mock_mode": False,
                    "message": "Successfully connected to Mealie!",
                    "base_url": self.base_url,
                    "recipe_count": total_recipes,
                    "food_count": total_foods,
                }
            except Exception as e:
                return {
                    "connected": False,
                    "mock_mode": False,
                    "message": f"Could not reach Mealie at {self.base_url}: {str(e)}",
                    "base_url": self.base_url,
                }

    async def get_all_foods(self) -> List[Dict[str, Any]]:
        """Fetch all food/ingredient items from Mealie's food database with paginated pacing."""
        if self.mock_mode:
            return []

        base_endpoints = [
            f"{self.base_url}/api/foods",
            f"{self.base_url}/api/households/foods",
            f"{self.base_url}/api/groups/foods",
        ]

        per_page = 25  # Safe pagination batch size to prevent DB pool pressure
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            for base_url in base_endpoints:
                foods: List[Dict[str, Any]] = []
                page = 1
                try:
                    while True:
                        resp = await client.get(
                            f"{base_url}?page={page}&perPage={per_page}",
                            headers=self.headers,
                        )
                        if resp.status_code != 200:
                            break
                        data = resp.json()
                        items = (
                            data.get("items", [])
                            if isinstance(data, dict)
                            else data
                            if isinstance(data, list)
                            else []
                        )
                        if not items:
                            break
                        foods.extend(items)
                        total = data.get("total", len(foods)) if isinstance(data, dict) else len(foods)
                        if len(foods) >= total or len(items) < per_page:
                            break
                        page += 1
                        await asyncio.sleep(0.05)

                    if foods:
                        logger.info(f"Fetched {len(foods)} food items from Mealie via {base_url}")
                        return foods
                except Exception as e:
                    logger.debug(f"Error fetching foods from {base_url}: {e}")

        return []

    async def get_full_recipe(self, slug_or_id: str) -> Optional[Dict[str, Any]]:
        """Fetch full recipe details including recipeIngredient from Mealie."""
        if self.mock_mode:
            for r in MOCK_RECIPES + MOCK_SIDES:
                if r.get("id") == slug_or_id or r.get("slug") == slug_or_id:
                    return r
            return None

        if slug_or_id in self._recipe_cache:
            return self._recipe_cache[slug_or_id]

        url = f"{self.base_url}/api/recipes/{slug_or_id}"
        try:
            async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
                resp = await client.get(url, headers=self.headers)
                if resp.status_code == 200:
                    data = resp.json()
                    self._recipe_cache[slug_or_id] = data
                    if data.get("slug"):
                        self._recipe_cache[data["slug"]] = data
                    if data.get("id"):
                        self._recipe_cache[data["id"]] = data
                    return data
        except Exception as e:
            logger.debug(f"Error fetching full recipe {slug_or_id}: {e}")
        return None

    async def enrich_recipe_ingredients(
        self, recipes: List[Dict[str, Any]], max_fetch: int = 50
    ) -> List[Dict[str, Any]]:
        """Ensure recipe objects have recipeIngredient populated by fetching full recipe details.
        
        Uses concurrency of 2 and pacing delays to avoid exhausting Mealie's internal SQLAlchemy connection pool.
        """
        if self.mock_mode or not recipes:
            return recipes

        missing_items = [
            r for r in recipes
            if not (r.get("recipeIngredient") or r.get("ingredients"))
            and (r.get("slug") or r.get("id"))
        ][:max_fetch]

        if not missing_items:
            return recipes

        # Throttle concurrent recipe detail queries so Mealie's pool (5 + 10 overflow) is never saturated
        sem = asyncio.Semaphore(2)

        async def fetch_one(r: Dict[str, Any]):
            slug_or_id = r.get("slug") or r.get("id")
            async with sem:
                await asyncio.sleep(0.05)  # Yield and give Mealie's worker pool time to recycle connections
                full = await self.get_full_recipe(slug_or_id)
                if full:
                    r["recipeIngredient"] = full.get("recipeIngredient") or full.get("ingredients") or []
                    if full.get("tools") and not r.get("tools"):
                        r["tools"] = full.get("tools")

        await asyncio.gather(*[fetch_one(r) for r in missing_items], return_exceptions=True)
        return recipes

    async def get_all_cookbook_recipes(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        """Fetch all recipes in the user's cookbook with their full ingredients, cached in memory."""
        now = time.time()
        if not force_refresh and self._cached_all_recipes is not None:
            if now - self._cached_all_recipes_time < self._recipes_cache_ttl:
                return self._cached_all_recipes

        if self.mock_mode:
            from app.mock_data import MOCK_RECIPES, MOCK_SIDES
            recipes = MOCK_RECIPES + MOCK_SIDES
            self._cached_all_recipes = recipes
            self._cached_all_recipes_time = now
            return recipes

        recipes: List[Dict[str, Any]] = []
        page = 1
        per_page = 25  # Keep under 30 items per page to prevent Mealie N+1 permission storms

        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            while True:
                try:
                    resp = await client.get(
                        f"{self.base_url}/api/recipes?page={page}&perPage={per_page}",
                        headers=self.headers,
                    )
                    if resp.status_code != 200:
                        break
                    data = resp.json()
                    items = (
                        data.get("items", [])
                        if isinstance(data, dict)
                        else data
                        if isinstance(data, list)
                        else []
                    )
                    if not items:
                        break
                    recipes.extend(items)
                    total = data.get("total", len(recipes)) if isinstance(data, dict) else len(recipes)
                    if len(recipes) >= total or len(items) < per_page:
                        break
                    page += 1
                    await asyncio.sleep(0.05)
                except Exception as e:
                    logger.warning(f"Error fetching recipe page {page}: {e}")
                    break

        if recipes:
            await self.enrich_recipe_ingredients(recipes, max_fetch=len(recipes))
            self._cached_all_recipes = recipes
            self._cached_all_recipes_time = now

        return recipes

    async def get_dinner_options(
        self,
        count: int = 3,
        mood: Optional[str] = None,
        protein: Optional[str] = None,
        tool: Optional[str] = None,
        cuisine: Optional[str] = None,
        pantry_only: bool = False,
        penalize_ids: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch recipe options with taxonomy-aware balanced selection, pantry status, and badges."""
        if penalize_ids:
            self.penalize_shuffled_recipes(penalize_ids)
        penalties = self.shuffle_cooldown.get_penalties()
        in_stock_set = pantry_manager.get_in_stock_set()

        if not self.mock_mode:
            try:
                all_recipes = await self.get_all_cookbook_recipes()
                if all_recipes:
                    # Auto-seed pantry strictly from actual cookbook recipes if empty
                    if pantry_manager.get_stats()["total"] == 0:
                        pantry_manager.seed_from_recipes(all_recipes)
                        in_stock_set = pantry_manager.get_in_stock_set()

                    # Filter for dinner recipes
                    dinner_recipes = [r for r in all_recipes if is_dinner_recipe(r)]
                    if not dinner_recipes:
                        dinner_recipes = all_recipes

                    # Attach pantry evaluation to candidate recipes
                    for r in dinner_recipes:
                        r["_pantry"] = pantry_manager.evaluate_recipe(r, in_stock_set)

                    needs_pantry_filter = pantry_only or mood in ("pantry", "pantry-ready")
                    if needs_pantry_filter:
                        ready_pool = [r for r in dinner_recipes if r["_pantry"]["is_ready"]]
                        if ready_pool:
                            ready_pool.sort(key=lambda r: 0 if r["_pantry"].get("status") == "ready" else 1)
                            candidate_items = ready_pool
                        else:
                            candidate_items = dinner_recipes
                    else:
                        candidate_items = dinner_recipes

                    selected = select_balanced_recipes(
                        candidate_items,
                        count=count,
                        mood=mood,
                        protein=protein,
                        tool=tool,
                        cuisine=cuisine,
                        penalized_recipes=penalties,
                    )

                    results = []
                    for r in selected:
                        tax = r.get("_taxonomy") or extract_recipe_taxonomy(r)
                        recipe_id = r.get("id") or r.get("slug")
                        # Derive category label
                        cat_label = "Dinner"
                        raw_cats = r.get("recipeCategory") or r.get("categories") or []
                        if raw_cats and isinstance(raw_cats, list):
                            first_c = raw_cats[0]
                            cat_label = first_c.get("name") if isinstance(first_c, dict) else str(first_c)

                        badges = list(tax.get("badges", []))
                        pantry_eval = r.get("_pantry") or {}
                        if needs_pantry_filter:
                            if pantry_eval.get("status") == "ready":
                                badges.insert(0, {"icon": "🟢", "label": "Ready to Cook", "type": "pantry"})
                            elif pantry_eval.get("status") == "almost_ready":
                                missing_p = pantry_eval.get("missing_perishables", []) or pantry_eval.get("missing_items", [])
                                target_item = missing_p[0] if missing_p else "1 item"
                                short_lbl = target_item if len(target_item) <= 16 else target_item[:15] + "…"
                                badges.insert(0, {"icon": "🟡", "label": f"Need: {short_lbl}", "type": "pantry"})

                        results.append(
                            {
                                "id": recipe_id,
                                "name": r.get("name", "Untitled Recipe"),
                                "slug": r.get("slug", ""),
                                "description": r.get("description") or "",
                                "totalTime": format_recipe_time(r),
                                "imageUrl": f"/api/recipe-image/{recipe_id}",
                                "category": cat_label,
                                "badges": badges[:3],
                                "tags": list(tax.get("tags", set())),
                                "tools": list(tax.get("tools", set())),
                                "servings": str(r.get("recipeYield") or r.get("recipeServings") or "").strip(),
                                "mealieUrl": (
                                    f"{self.base_url}/g/{settings.mealie_group_slug or 'home'}/r/{r.get('slug')}"
                                    if self.base_url and r.get("slug")
                                    else None
                                ),
                                "pantry": r.get("_pantry", {
                                    "is_ready": True,
                                    "missing_count": 0,
                                    "missing_items": [],
                                    "in_stock_items": [],
                                    "is_full_pantry": True,
                                }),
                                "is_mock": False,
                            }
                        )
                    return results
                else:
                    logger.warning("Mealie returned 0 recipes, falling back to mock options.")
            except Exception as e:
                logger.warning(f"Failed to connect to Mealie ({e}), falling back to mock options.")

        # Fallback / Mock Mode: Auto-seed pantry if empty and evaluate MOCK_RECIPES
        if pantry_manager.get_stats()["total"] == 0:
            pantry_manager.seed_from_recipes(MOCK_RECIPES)
            in_stock_set = pantry_manager.get_in_stock_set()

        for m in MOCK_RECIPES:
            m["_pantry"] = pantry_manager.evaluate_recipe(m, in_stock_set)

        mock_candidates = MOCK_RECIPES
        is_pantry_mode = pantry_only or mood in ("pantry", "pantry-ready")
        if is_pantry_mode:
            ready_mocks = [m for m in MOCK_RECIPES if m["_pantry"]["is_ready"]]
            if ready_mocks:
                ready_mocks.sort(key=lambda m: 0 if m["_pantry"].get("status") == "ready" else 1)
                mock_candidates = ready_mocks

        selected_mocks = select_balanced_recipes(
            mock_candidates,
            count=count,
            mood=mood,
            protein=protein,
            tool=tool,
            cuisine=cuisine,
            penalized_recipes=penalties,
        )
        results = []
        for m in selected_mocks:
            tax = m.get("_taxonomy") or extract_recipe_taxonomy(m)
            badges = list(tax.get("badges", []))
            pantry_eval = m.get("_pantry") or {}
            if is_pantry_mode:
                if pantry_eval.get("status") == "ready":
                    badges.insert(0, {"icon": "🟢", "label": "Ready to Cook", "type": "pantry"})
                elif pantry_eval.get("status") == "almost_ready":
                    missing_p = pantry_eval.get("missing_perishables", []) or pantry_eval.get("missing_items", [])
                    target_item = missing_p[0] if missing_p else "1 item"
                    short_lbl = target_item if len(target_item) <= 16 else target_item[:15] + "…"
                    badges.insert(0, {"icon": "🟡", "label": f"Need: {short_lbl}", "type": "pantry"})
            results.append(
                {
                    "id": m["id"],
                    "name": m["name"],
                    "slug": m["slug"],
                    "description": m["description"],
                    "totalTime": m["totalTime"],
                    "imageUrl": f"/api/recipe-image/{m['id']}",
                    "category": m.get("category", "Dinner"),
                    "badges": badges[:3],
                    "tags": list(tax.get("tags", set())),
                    "tools": list(tax.get("tools", set())),
                    "emoji": m.get("emoji", "🥘"),
                    "pantry": m.get("_pantry", {
                        "is_ready": True,
                        "missing_count": 0,
                        "missing_items": [],
                        "in_stock_items": [],
                        "is_full_pantry": True,
                    }),
                    "is_mock": True,
                }
            )
        return results

    def _sample_mock_sides(
        self,
        count: int,
        penalties: Dict[str, float],
        exclude_ids: Optional[set] = None,
    ) -> List[Dict[str, Any]]:
        """Select mock sides while respecting active shuffle cooldown penalties."""
        excluded = exclude_ids or set()
        candidates = [m for m in MOCK_SIDES if m["id"] not in excluded]
        if len(candidates) <= count:
            return list(candidates)

        fresh = [m for m in candidates if m["id"] not in penalties]
        cooldown = [m for m in candidates if m["id"] in penalties]

        picked: List[Dict[str, Any]] = []
        if fresh:
            picked.extend(random.sample(fresh, min(count, len(fresh))))
        if len(picked) < count and cooldown:
            weights = _cooldown_fallback_weights(cooldown, penalties)
            picked.extend(_pick_weighted_without_replacement(cooldown, weights, count - len(picked)))
        random.shuffle(picked)
        return picked

    async def get_side_options(
        self,
        count: int = 3,
        penalize_ids: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch side dish options from Mealie, falling back to curated mock sides if needed."""
        if penalize_ids:
            self.penalize_shuffled_recipes(penalize_ids)
        penalties = self.shuffle_cooldown.get_penalties()

        if not self.mock_mode:
            try:
                all_recipes = await self.get_all_cookbook_recipes()
                if all_recipes:
                    selected = select_side_recipes(
                        all_recipes,
                        count=count,
                        penalized_recipes=penalties,
                    )
                    results = []
                    for r in selected:
                        recipe_id = r.get("id") or r.get("slug")
                        tax = r.get("_taxonomy") or extract_recipe_taxonomy(r)
                        results.append(
                            {
                                "id": recipe_id,
                                "name": r.get("name", "Side Dish"),
                                "slug": r.get("slug", ""),
                                "description": r.get("description") or "A tasty side to complement dinner.",
                                "totalTime": format_recipe_time(r),
                                "imageUrl": f"/api/recipe-image/{recipe_id}",
                                "category": "Side Dish",
                                "badges": tax.get("badges", []),
                                "emoji": "🥗",
                                "is_mock": False,
                            }
                        )
                    if len(results) < count:
                        needed = count - len(results)
                        existing_ids = {r["id"] for r in results}
                        for m in self._sample_mock_sides(needed, penalties, exclude_ids=existing_ids):
                            results.append(
                                {
                                    "id": m["id"],
                                    "name": m["name"],
                                    "slug": m["slug"],
                                    "description": m["description"],
                                    "totalTime": m["totalTime"],
                                    "imageUrl": f"/api/recipe-image/{m['id']}",
                                    "category": m.get("category", "Side Dish"),
                                    "badges": [{"icon": "✨", "label": "Pantry Fav", "type": "vibe"}],
                                    "emoji": m.get("emoji", "🥗"),
                                    "is_mock": True,
                                }
                            )
                    return results[:count]
            except Exception as e:
                logger.warning(f"Error querying Mealie for sides, using fallback: {e}")

        # In mock mode or fallback
        sample_sides = self._sample_mock_sides(count, penalties)
        return [
            {
                "id": m["id"],
                "name": m["name"],
                "slug": m["slug"],
                "description": m["description"],
                "totalTime": m["totalTime"],
                "imageUrl": f"/api/recipe-image/{m['id']}",
                "category": m.get("category", "Side Dish"),
                "badges": [{"icon": "✨", "label": "Pantry Fav", "type": "vibe"}],
                "emoji": m.get("emoji", "🥗"),
                "is_mock": True,
            }
            for m in sample_sides
        ]

    def _find_cached_recipe(self, recipe_id: str) -> Optional[Dict[str, Any]]:
        """Look up a recipe by ID or slug in in-memory caches."""
        if not recipe_id:
            return None
        cached = self._recipe_cache.get(recipe_id)
        if cached:
            return cached
        if self._cached_all_recipes:
            for r in self._cached_all_recipes:
                if r.get("id") == recipe_id or r.get("slug") == recipe_id:
                    return r
        return None

    async def search_recipes(
        self,
        query: str,
        limit: int = 8,
        scope: str = "all",
    ) -> List[Dict[str, Any]]:
        """Search cookbook recipes by name, tags, categories, tools, ingredients, or description.

        Searches across all cookbook recipes so users can find any Mealie recipe by name,
        while using `scope` ("main", "side", or "all") as a ranking boost rather than a hard filter.
        """
        q = (query or "").strip()
        if not q:
            return []

        limit = max(1, min(int(limit or 8), 25))
        scope_norm = (scope or "all").strip().lower()

        all_recipes = await self.get_all_cookbook_recipes()
        if not all_recipes:
            return []

        if pantry_manager.get_stats()["total"] == 0:
            pantry_manager.seed_from_recipes(all_recipes)
        in_stock_set = pantry_manager.get_in_stock_set()

        q_lower = q.lower()
        tokens = [t for t in re.split(r"\s+", q_lower) if t]
        if not tokens:
            return []

        seen_keys = set()
        scored: List[Tuple[float, str, Dict[str, Any], Dict[str, Any], Dict[str, Any], bool, str]] = []

        for r in all_recipes:
            recipe_id = r.get("id") or r.get("slug")
            if not recipe_id or recipe_id in seen_keys:
                continue
            seen_keys.add(recipe_id)

            name_raw = str(r.get("name") or "")
            name_lower = name_raw.lower()
            name_words = re.findall(r"[a-z0-9]+", name_lower)

            tax = r.get("_taxonomy") or extract_recipe_taxonomy(r)

            meta_parts: List[str] = []
            for field in ("recipeCategory", "categories", "tags", "tools"):
                raw_val = r.get(field) or []
                if isinstance(raw_val, list):
                    for item in raw_val:
                        if isinstance(item, dict):
                            if item.get("name"):
                                meta_parts.append(str(item["name"]))
                            if item.get("slug"):
                                meta_parts.append(str(item["slug"]))
                        elif item:
                            meta_parts.append(str(item))
                elif raw_val:
                    meta_parts.append(str(raw_val))
            if r.get("category"):
                meta_parts.append(str(r["category"]))
            for t_name in tax.get("tags", set()):
                meta_parts.append(str(t_name))
            for tool_name in tax.get("tools", set()):
                meta_parts.append(str(tool_name))
            meta_lower = " ".join(meta_parts).lower()

            ing_parts: List[str] = []
            for ing in (r.get("recipeIngredient") or r.get("ingredients") or []):
                if isinstance(ing, dict):
                    food = ing.get("food")
                    if isinstance(food, dict) and food.get("name"):
                        ing_parts.append(str(food["name"]))
                    elif isinstance(food, str):
                        ing_parts.append(food)
                    if ing.get("display"):
                        ing_parts.append(str(ing["display"]))
                    elif ing.get("note"):
                        ing_parts.append(str(ing["note"]))
                elif isinstance(ing, str):
                    ing_parts.append(ing)
            ing_lower = " ".join(ing_parts).lower()

            desc_lower = str(r.get("description") or "").lower()
            combined = f"{name_lower} {meta_lower} {ing_lower} {desc_lower}"

            # Every query token must match somewhere in the recipe
            if not all(tok in combined for tok in tokens):
                continue

            score = 0.0
            name_token_hits = sum(1 for tok in tokens if tok in name_lower)
            if name_lower == q_lower:
                score += 120.0
            elif name_lower.startswith(q_lower):
                score += 95.0
            elif any(w.startswith(q_lower) for w in name_words):
                score += 80.0
            elif q_lower in name_lower:
                score += 70.0
            elif name_token_hits == len(tokens):
                score += 55.0
            elif name_token_hits > 0:
                score += 25.0 * (name_token_hits / len(tokens))

            if q_lower in meta_lower:
                score += 32.0
            elif all(tok in meta_lower for tok in tokens):
                score += 22.0
            elif any(tok in meta_lower for tok in tokens):
                score += 8.0

            if q_lower in ing_lower:
                score += 24.0
            elif all(tok in ing_lower for tok in tokens):
                score += 18.0
            elif any(tok in ing_lower for tok in tokens):
                score += 6.0

            if q_lower in desc_lower:
                score += 12.0
            elif all(tok in desc_lower for tok in tokens):
                score += 8.0

            if name_token_hits == len(tokens) or q_lower in name_lower:
                match_field = "name"
            elif name_token_hits > 0:
                match_field = "name"
            elif any(tok in ing_lower for tok in tokens) and not all(tok in meta_lower for tok in tokens):
                match_field = "ingredient"
            elif any(tok in meta_lower for tok in tokens):
                match_field = "tag"
            else:
                match_field = "description"

            side_flag = is_side_recipe(tax, r)
            dinner_flag = is_dinner_recipe(tax)
            if scope_norm == "side" and side_flag:
                score += 15.0
            elif scope_norm == "main" and dinner_flag:
                score += 8.0

            pantry_eval = pantry_manager.evaluate_recipe(r, in_stock_set)
            if pantry_eval.get("status") == "ready":
                score += 2.0
            elif pantry_eval.get("status") == "almost_ready":
                score += 1.0

            scored.append((score, name_lower, r, tax, pantry_eval, side_flag, match_field))

        scored.sort(key=lambda item: (-item[0], item[1]))

        results: List[Dict[str, Any]] = []
        for _, _, r, tax, pantry_eval, side_flag, match_field in scored[:limit]:
            recipe_id = r.get("id") or r.get("slug")
            cat_label = "Side Dish" if side_flag else "Dinner"
            raw_cats = r.get("recipeCategory") or r.get("categories") or []
            if raw_cats and isinstance(raw_cats, list):
                first_c = raw_cats[0]
                cat_label = first_c.get("name") if isinstance(first_c, dict) else str(first_c)
            elif r.get("category"):
                cat_label = str(r["category"])

            is_mock = self.mock_mode
            results.append(
                {
                    "id": recipe_id,
                    "name": r.get("name", "Untitled Recipe"),
                    "slug": r.get("slug", ""),
                    "description": r.get("description") or "",
                    "totalTime": format_recipe_time(r),
                    "imageUrl": f"/api/recipe-image/{recipe_id}",
                    "category": cat_label,
                    "badges": list(tax.get("badges", []))[:3],
                    "tags": list(tax.get("tags", set())),
                    "tools": list(tax.get("tools", set())),
                    "servings": str(r.get("recipeYield") or r.get("recipeServings") or "").strip(),
                    "mealieUrl": (
                        f"{self.base_url}/g/{settings.mealie_group_slug or 'home'}/r/{r.get('slug')}"
                        if not is_mock and self.base_url and r.get("slug")
                        else None
                    ),
                    "emoji": r.get("emoji") or ("🥗" if side_flag else "🥘"),
                    "pantry": pantry_eval,
                    "is_side": side_flag,
                    "match_field": match_field,
                    "is_mock": is_mock,
                }
            )
        return results

    async def get_recipe_image(self, recipe_id: str) -> Tuple[bytes, str]:
        """Proxy recipe image from Mealie, or serve generated SVG if unavailable or mock."""
        # Check if recipe is in mock collection
        mock_recipe = next((m for m in MOCK_RECIPES if m["id"] == recipe_id), None)
        if not mock_recipe:
            mock_recipe = next((m for m in MOCK_SIDES if m["id"] == recipe_id), None)

        if not self.mock_mode and not mock_recipe:
            try:
                # Try original.webp first, then min-original.webp
                endpoints = [
                    f"{self.base_url}/api/media/recipes/{recipe_id}/images/original.webp",
                    f"{self.base_url}/api/media/recipes/{recipe_id}/images/min-original.webp",
                ]
                async with httpx.AsyncClient(timeout=6.0) as client:
                    for url in endpoints:
                        resp = await client.get(url, headers=self.headers)
                        if resp.status_code == 200:
                            content_type = resp.headers.get("content-type", "image/webp")
                            return resp.content, content_type
            except Exception as e:
                logger.warning(f"Error fetching image for recipe {recipe_id} from Mealie: {e}")

        # Return mock SVG
        if mock_recipe:
            svg = generate_recipe_svg(
                title=mock_recipe["name"],
                emoji=mock_recipe.get("emoji", "🍽️"),
                c1=mock_recipe.get("gradient", ("#f59e0b", "#b45309"))[0],
                c2=mock_recipe.get("gradient", ("#f59e0b", "#b45309"))[1],
            )
        else:
            svg = generate_recipe_svg(title="Delicious Dinner", emoji="🥘")

        return svg.encode("utf-8"), "image/svg+xml"

    async def submit_choice(
        self,
        recipe_id: Optional[str] = None,
        custom_note: Optional[str] = None,
        side_recipe_id: Optional[str] = None,
        side_custom_note: Optional[str] = None,
        target_date: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Submit the selected recipe or custom craving, plus optional side dish to Mealie."""
        today_str = target_date.strip() if target_date and target_date.strip() else date.today().isoformat()
        dish_name = "Dinner"
        total_time = None
        recipe_slug = None
        is_custom = False

        external_url = None
        source_domain = None

        if recipe_id:
            # Check mock recipes first (both mains and sides in case a side was picked via search)
            mock_recipe = next((m for m in MOCK_RECIPES + MOCK_SIDES if m["id"] == recipe_id), None)
            if mock_recipe:
                dish_name = mock_recipe["name"]
                total_time = mock_recipe.get("totalTime")
                recipe_slug = mock_recipe.get("slug")
            elif not self.mock_mode:
                cached_r = self._find_cached_recipe(recipe_id)
                if cached_r:
                    dish_name = cached_r.get("name", "Selected Recipe")
                    total_time = format_recipe_time(cached_r)
                    recipe_slug = cached_r.get("slug")
                else:
                    try:
                        async with httpx.AsyncClient(timeout=4.0) as client:
                            r_resp = await client.get(
                                f"{self.base_url}/api/recipes/{recipe_id}",
                                headers=self.headers,
                            )
                            if r_resp.status_code == 200:
                                r_data = r_resp.json()
                                dish_name = r_data.get("name", "Selected Recipe")
                                total_time = format_recipe_time(r_data)
                                recipe_slug = r_data.get("slug")
                    except Exception as e:
                        logger.debug(f"Could not retrieve recipe metadata for {recipe_id}: {e}")

            payload: Dict[str, Any] = {
                "date": today_str,
                "entryType": "dinner",
                "recipeId": recipe_id,
                "title": "",
                "text": "",
            }
        elif custom_note:
            found_url = extract_url_from_text(custom_note)
            if found_url:
                external_url = found_url
                source_domain = clean_domain(found_url)
                # Fetch clean title from webpage (fast 3-4s timeout)
                page_title, _ = await fetch_recipe_url_info(found_url)

                text_without_url = custom_note.replace(found_url, "").strip(" -:–—\t\r\n")
                dish_name = page_title or text_without_url or f"Recipe from {source_domain}"
                is_custom = True

                note_lines = []
                if text_without_url:
                    note_lines.append(f"Note: {text_without_url}")
                note_lines.append(f"Recipe Link: {found_url}")
                note_lines.append(f"Source: {source_domain}")

                payload = {
                    "date": today_str,
                    "entryType": "dinner",
                    "title": dish_name,
                    "text": "\n\n".join(note_lines),
                    "recipeId": None,
                }
            else:
                dish_name = custom_note
                is_custom = True
                payload = {
                    "date": today_str,
                    "entryType": "dinner",
                    "title": custom_note,
                    "text": custom_note,
                    "recipeId": None,
                }
        else:
            raise ValueError("Either recipe_id or custom_note must be provided")

        # Parse side dish (if any)
        side_name = None
        side_time = None
        side_slug = None
        side_is_custom = False
        side_external_url = None
        side_source_domain = None
        side_emoji = None
        side_payload = None

        if side_recipe_id:
            mock_side = next((m for m in MOCK_SIDES + MOCK_RECIPES if m["id"] == side_recipe_id), None)
            if mock_side:
                side_name = mock_side["name"]
                side_time = mock_side.get("totalTime")
                side_slug = mock_side.get("slug")
                side_emoji = mock_side.get("emoji", "🥗")
                side_payload = {
                    "date": today_str,
                    "entryType": "dinner",
                    "title": f"Side: {side_name}",
                    "text": f"Side: {side_name}",
                    "recipeId": None,
                }
            elif not self.mock_mode:
                cached_s = self._find_cached_recipe(side_recipe_id)
                if cached_s:
                    side_name = cached_s.get("name", "Selected Side")
                    side_time = format_recipe_time(cached_s)
                    side_slug = cached_s.get("slug")
                    side_emoji = "🥗"
                else:
                    try:
                        async with httpx.AsyncClient(timeout=4.0) as client:
                            s_resp = await client.get(
                                f"{self.base_url}/api/recipes/{side_recipe_id}",
                                headers=self.headers,
                            )
                            if s_resp.status_code == 200:
                                s_data = s_resp.json()
                                side_name = s_data.get("name", "Selected Side")
                                side_time = format_recipe_time(s_data)
                                side_slug = s_data.get("slug")
                                side_emoji = "🥗"
                    except Exception as e:
                        logger.debug(f"Could not retrieve side metadata for {side_recipe_id}: {e}")

                side_payload = {
                    "date": today_str,
                    "entryType": "dinner",
                    "recipeId": side_recipe_id,
                    "title": "",
                    "text": "",
                }
        elif side_custom_note:
            side_is_custom = True
            found_side_url = extract_url_from_text(side_custom_note)
            if found_side_url:
                side_external_url = found_side_url
                side_source_domain = clean_domain(found_side_url)
                page_title, _ = await fetch_recipe_url_info(found_side_url)
                text_without_url = side_custom_note.replace(found_side_url, "").strip(" -:–—\t\r\n")
                side_name = page_title or text_without_url or f"Side from {side_source_domain}"
                side_emoji = "🌐"
                side_payload = {
                    "date": today_str,
                    "entryType": "dinner",
                    "title": f"Side: {side_name}",
                    "text": f"Side Recipe Link: {found_side_url}\nSource: {side_source_domain}",
                    "recipeId": None,
                }
            else:
                side_name = side_custom_note
                side_emoji = "🥗"
                side_payload = {
                    "date": today_str,
                    "entryType": "dinner",
                    "title": f"Side: {side_custom_note}",
                    "text": f"Side: {side_custom_note}",
                    "recipeId": None,
                }

        emoji = "🌐" if external_url else ("🍜" if is_custom else "🥘")
        plan = {
            "date": today_str,
            "dish_name": dish_name,
            "total_time": total_time,
            "recipe_slug": recipe_slug,
            "is_custom": is_custom,
            "external_url": external_url,
            "source_domain": source_domain,
            "emoji": emoji,
            "side_name": side_name,
            "side_time": side_time,
            "side_slug": side_slug,
            "side_emoji": side_emoji,
            "side_external_url": side_external_url,
            "side_source_domain": side_source_domain,
            "side_is_custom": side_is_custom,
        }

        if self.mock_mode:
            logger.info(f"[Mock Mode] Submitted dinner choice for {today_str}: {payload}, side: {side_payload}")
            self._cached_date_plans[today_str] = plan
            if today_str == date.today().isoformat():
                self._cached_today_plan = plan
            return {
                "status": "success",
                "message": "Meal plan updated (Mock mode)",
                **plan,
                "entry": payload,
                "side_entry": side_payload,
            }

        # Clear any existing dinner entries for target date in Mealie so exactly that day's meal and side exist
        try:
            await self.clear_date_dinner_entries(today_str)
        except Exception as e:
            logger.warning(f"Could not clear prior dinner entries for {today_str}: {e}")

        endpoints = [
            f"{self.base_url}/api/households/mealplans",
            f"{self.base_url}/api/households/mealplans/",
            f"{self.base_url}/api/groups/mealplans",
            f"{self.base_url}/api/groups/mealplans/",
        ]

        last_error = ""
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            for url in endpoints:
                try:
                    resp = await client.post(
                        url,
                        headers={
                            "Authorization": f"Bearer {self.token}",
                            "Content-Type": "application/json",
                            "Accept": "application/json",
                        },
                        json=payload,
                    )
                    if resp.status_code in (200, 201):
                        logger.info(f"Successfully posted dinner choice to Mealie ({url}): {resp.text}")

                        # Also submit side dish if selected
                        if side_payload:
                            try:
                                await client.post(
                                    url,
                                    headers={
                                        "Authorization": f"Bearer {self.token}",
                                        "Content-Type": "application/json",
                                        "Accept": "application/json",
                                    },
                                    json=side_payload,
                                )
                                logger.info(f"Successfully posted side dish to Mealie ({url})")
                            except Exception as side_err:
                                logger.warning(f"Could not post side dish entry: {side_err}")

                        self._cached_date_plans[today_str] = plan
                        if today_str == date.today().isoformat():
                            self._cached_today_plan = plan
                        return {
                            "status": "success",
                            "message": "Meal plan updated",
                            **plan,
                        }
                    elif resp.status_code in (404, 405):
                        last_error = f"Mealie API error ({resp.status_code}) on {url}: {resp.text}"
                        continue
                    else:
                        logger.error(f"Mealie error ({resp.status_code}) on {url}: {resp.text}")
                        raise RuntimeError(f"Mealie API error ({resp.status_code}): {resp.text}")
                except RuntimeError:
                    raise
                except Exception as e:
                    last_error = str(e)
                    continue

        raise RuntimeError(last_error or "Failed to submit meal plan: no valid endpoint responded.")


mealie_client = MealieClient()
