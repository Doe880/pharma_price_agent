"""Controls and charts for the marketplace section of a selected XLSX snapshot."""
import json
import os
import tempfile
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st

import marketplace as mp


def controls(available):
    enabled = st.checkbox("Собирать Wildberries и Ozon", disabled=not available,
                          help="Расходует кредиты ZenRows отдельно от аптек. Нужен ZENROWS_API_KEY в Secrets.")
    if not enabled:
        return {}
    sites = st.multiselect("Площадки для сбора", [mp.WB, mp.OZ], default=[mp.WB, mp.OZ])
    texts = st.checkbox("Отзывы и вопросы покупателей", value=True)
    limit = st.number_input("Лимит запросов ZenRows для маркетплейсов", 1, 48, 32 if texts else 16)
    st.caption("Лимит в вызовах API, стоимость каждого зависит от тарифа. Включите «Использовать подключённые API» "
               "для разметки текстов в Luna. Настройки ссылок находятся на вкладке «Маркетплейсы».")
    return dict(markets=sites, market_limit=int(limit), market_texts=texts)


def edit_links(data_dir):
    with st.expander("Карточки для мониторинга · добавить продавца или уточнить ссылку"):
        st.caption("Первой проверяется указанная карточка. Поиск подбирает дополнительные предложения. "
                   "Вставьте до трёх прямых ссылок на площадку для каждого товара, по одной в строке. "
                   "Список общий для этого приложения и действует со следующего сбора.")
        try:
            values = mp.settings(data_dir)
        except (ValueError, OSError):
            values = mp.validate_links({})
            st.warning("Не удалось прочитать список. Показаны начальные ссылки.")
        with st.form("marketplace_urls"):
            edited = {}
            for sku, label in mp.QUERIES.items():
                st.markdown("**" + label + " · №30**")
                for col, site in zip(st.columns(2), mp.ROOTS):
                    key = site + "|" + sku
                    lines = col.text_area(site, value="\n".join(values[key]), key="links_" + key, height=76)
                    edited[key] = [v.strip() for v in lines.splitlines() if v.strip()]
            if st.form_submit_button("Сохранить ссылки"):
                try:
                    validated = mp.validate_links(edited)
                    data_dir.mkdir(parents=True, exist_ok=True)
                    with tempfile.NamedTemporaryFile("w", dir=data_dir, encoding="utf-8", delete=False) as out:
                        json.dump(validated, out, ensure_ascii=False)
                    Path(out.name).replace(data_dir / "marketplace_links.json")
                    st.success("Ссылки сохранены. Запустите сбор в боковой панели.")
                except ValueError as exc:
                    st.error(str(exc))
                except OSError:
                    st.error("Не удалось записать список ссылок.")


def saved_ozon(data_dir, table):
    with st.expander("Ozon · загрузить сохранённую страницу отзывов без ZenRows"):
        st.caption("Если автоматический сбор не сработал, откройте ссылку в окне инкогнито без входа "
                   "в аккаунт. Дождитесь цен и отзывов, прокрутите страницу, нажмите Ctrl+S и выберите "
                   "«Веб-страница полностью». Загрузите только файл .html или .htm до 12 МБ, без папки ресурсов. "
                   "Файл обрабатывается на сервере приложения. Не загружайте страницы с личными данными.")
        try:
            links = mp.settings(data_dir)
        except (ValueError, OSError):
            st.warning("Проверьте сохранённые ссылки на карточки.")
            return
        choices = [(sku, url) for sku in mp.QUERIES for url in links["Ozon|" + sku]]
        if not choices:
            st.info("Сначала укажите прямую ссылку на карточку Ozon в настройках.")
            return
        sku, url = st.selectbox("Карточка для файла", choices, key="mp_saved_link",
            format_func=lambda pair: mp.QUERIES[pair[0]] + " · " + mp.url_card(mp.OZ, pair[1])[1])
        code = mp.url_card(mp.OZ, url)[1]
        st.link_button("Открыть отзывы на Ozon", mp.extra_url(mp.OZ, url, "Отзывы"))
        upload = st.file_uploader("Страница отзывов Ozon", type=["html", "htm"], key="mp_file_" + code)
        if upload is None:
            return
        if upload.size > 12_000_000:
            st.error("Файл больше 12 МБ. Сохраните страницу с меньшим количеством отзывов.")
            return
        from agent import ROOT, MONEY_FORMAT, format_table
        from openpyxl import Workbook
        from io import BytesIO
        try:
            spec = json.loads((ROOT / "catalog.json").read_text(encoding="utf-8"))["products"][sku]
            report = mp.saved_reviews(upload.getvalue().decode("utf-8-sig"), sku, spec, url)
        except (ValueError, TypeError, mp.etree.Error, RecursionError):
            st.warning("Не удалось подтвердить товар. Проверьте артикул, название, упаковку и формат HTML.")
            return
        if not report[mp.MAIN] and not report[mp.TEXTS]:
            st.warning("В файле нет распознанных цен и отзывов. Проверьте, что они видны в сохранённой странице.")
            return
        st.caption("Отдельный результат из файла. Время в таблице — момент импорта. Дата актуальности цен "
                   "зависит от сохранённой страницы. История и автоматические отчёты не изменены.")
        for name, fields in [(mp.MAIN, ["Артикул", "Цена", "Цена по условию", "Условие", "Регион", "Время МСК"]),
                             (mp.TEXTS, ["Артикул", "Дата", "Текст", "Источник"])]:
            if report[name]:
                table(pd.DataFrame(report[name], columns=mp.HEADERS[name])[fields])
        book = Workbook()
        book.remove(book.active)
        mp.add_sheets(book, report, format_table, MONEY_FORMAT)
        output = BytesIO()
        book.save(output)
        st.download_button("Скачать данные из файла в Excel", output.getvalue(), f"ozon_import_{code}.xlsx")


def quick_check(data_dir, table):
    with st.expander("Проверить один товар · цена и отзывы"):
        st.caption("Проверка без запуска аптек и ИИ. Использует первую сохранённую ссылку или поиск. "
                   "До 4 вызовов ZenRows по прямой ссылке, до 6 с поиском. Данные пробы не изменяют историю и Excel.")
        left, right = st.columns(2)
        site = left.selectbox("Площадка для проверки", list(mp.ROOTS), key="mp_probe_site")
        sku = right.selectbox("Товар для проверки", list(mp.QUERIES), format_func=mp.QUERIES.__getitem__,
                              key="mp_probe_sku")
        key = os.getenv("ZENROWS_API_KEY", "").strip()
        if st.button("Проверить цену и отзывы", disabled=not key):
            from agent import ROOT, fetch_html, zenrows_html
            from dashboard_collection import collection_guard
            st.session_state.pop("mp_probe", None)
            try:
                with collection_guard(data_dir), st.spinner("Проверяю карточку и страницу отзывов…"):
                    catalog = json.loads((ROOT / "catalog.json").read_text(encoding="utf-8"))
                    result = mp.collect(catalog, data_dir, lambda url: zenrows_html(url, key),
                                        limit=6, sites=(site,), probe=(sku, site),
                                        fallback=lambda url: zenrows_html(url, key, render=True), direct=fetch_html)
                    st.session_state["mp_probe"] = (site, sku, result)
            except (OSError, ValueError, KeyError) as exc:
                st.error(str(exc) if isinstance(exc, ValueError) else "Не удалось запустить проверку.")
        saved = st.session_state.get("mp_probe")
        if saved and saved[:2] == (site, sku):
            result = saved[2]
            offers = pd.DataFrame(result[mp.MAIN], columns=mp.HEADERS[mp.MAIN])
            texts = pd.DataFrame(result[mp.TEXTS], columns=mp.HEADERS[mp.TEXTS])
            log = pd.DataFrame(result[mp.LOG], columns=mp.HEADERS[mp.LOG])
            prices = offers[["Цена", "Цена по условию"]].notna().any(axis=1).sum()
            reviews = texts["Тип"].eq("Отзывы").sum()
            st.write(f"Карточек с ценой — {prices}. Текстов отзывов — {reviews}. Вызовов ZenRows — {int(log['Запросов'].sum())}.")
            if not offers.empty:
                table(offers[["Площадка", "Артикул", "Цена", "Цена по условию", "Условие", "Наличие", "Карточка"]])
            if not texts.empty:
                table(texts[["Тип", "Дата", "Текст", "Источник"]], row_height=80)
            table(log[["Этап", "Результат", "Запросов", "Источник"]])
            st.caption("Ниже — выбранный Excel-отчёт. Чтобы обновить его, нажмите «Собрать свежие данные».")


def render(data_dir, data, filters, table, chart):
    st.subheader("Wildberries и Ozon")
    st.caption("Хепиклим форте, Инстиго для него и для неё, Амула Про. Данные гостевой витрины. "
               "Регион указан по странице. Фильтр города аптек здесь не применяется.")
    quick_check(data_dir, table)
    saved_ozon(data_dir, table)
    edit_links(data_dir)
    checks = data(mp.LOG)
    if checks.empty:
        st.info("В этом отчёте нет сбора маркетплейсов. В боковой панели включите «Собирать Wildberries и Ozon» "
                "и нажмите «Собрать свежие данные». Понадобится ZENROWS_API_KEY.")
        return
    selected = st.multiselect("Площадки в отчёте", list(mp.ROOTS), default=list(mp.ROOTS))
    def subset(name):
        frame = filters(data(name), geo=False)
        return frame[frame["Площадка"].isin(selected)].copy() if not frame.empty else frame
    offers, history, texts = (subset(name) for name in (mp.MAIN, mp.HISTORY, mp.TEXTS))
    total = int(pd.to_numeric(checks["Запросов"], errors="coerce").sum())
    kpi = st.columns(5)
    kpi[0].metric("Карточек в выборке", len(offers))
    kpi[1].metric("Продавцов с названием", offers["Продавец"].nunique() if len(offers) else 0)
    kpi[2].metric("Вопросов в базе", int(texts["Тип"].eq("Вопросы").sum()) if len(texts) else 0)
    kpi[3].metric("Отзывов в базе", int(texts["Тип"].eq("Отзывы").sum()) if len(texts) else 0)
    kpi[4].metric("Вызовов ZenRows за сбор", total)
    scoped_checks = subset(mp.LOG)
    failed = scoped_checks["Результат"].fillna("").str.contains("HTTP 422", regex=False)
    if offers.empty and scoped_checks["Результат"].fillna("").str.contains("RESP001", regex=False).any():
        st.warning("ZenRows не получил страницу (RESP001). Наличие и цены неизвестны. Для Ozon можно "
                   "загрузить сохранённую страницу отзывов выше без повторных вызовов ZenRows.")
    elif offers.empty and failed.any():
        st.warning("ZenRows вернул HTTP 422. Текущие цены не подтверждены. Это не означает, что товара нет. "
                   "Откройте «Проверить один товар · цена и отзывы» выше. Результаты отдельных попыток приведены ниже.")
    elif offers.empty:
        st.warning("Нет подтверждённых предложений в текущей выборке. Проверьте ссылки и результаты запросов ниже.")
    elif not offers[["Цена", "Цена по условию"]].notna().any().any():
        st.info("В выбранных карточках нет подтверждённых цен. Проверьте наличие и результаты запросов.")
    if not texts.empty:
        st.caption("Отзывы и вопросы в базе включают предыдущие сборы. Дата первого сбора указана в таблице текстов.")
    with st.expander("Результаты запросов и пропуски", expanded=offers.empty):
        table(checks)
    if not offers.empty:
        st.subheader("Цены и продавцы")
        st.caption("Скидка рассчитана от зачёркнутой до обычной цены. Позиция — номер среди уникальных карточек "
                   "в загруженной части выдачи, включая рекламу. Пропуски означают, что значение не подтверждено.")
        table(offers[["Товар", "Площадка", "Продавец", "Цена", "Цена по условию", "Условие", "Старая цена",
                      "Скидка", "Наличие", "Регион", "Рейтинг", "Отзывов", "Вопросов", "Запрос", "Позиция",
                      "Артикул", "Время МСК", "Карточка"]])
        sellers = offers.dropna(subset=["Продавец"]).groupby(["Площадка", "Продавец", "Регион"], as_index=False).agg(
            Карточек=("Артикул", "nunique"), Товаров=("SKU", "nunique"), **{"Макс. скидка": ("Скидка", "max")})
        if not sellers.empty:
            with st.expander("Сводка по продавцам"):
                table(sellers)
    if not history.empty:
        st.subheader("Динамика")
        indicator = st.radio("Показатель маркетплейсов", ["Цена", "Цена по условию", "Скидка", "Позиция"], horizontal=True)
        history["Время МСК"] = pd.to_datetime(history["Время МСК"], errors="coerce")
        history[indicator] = pd.to_numeric(history[indicator], errors="coerce")
        trend = history.dropna(subset=["Время МСК", indicator]).copy()
        if trend.empty:
            st.caption("Нет замеров этого показателя.")
        else:
            fields = ["Площадка", "Продавец", "Артикул", "Регион"]
            if indicator == "Цена по условию":
                fields.append("Условие")
            trend["Серия"] = trend[fields].fillna("—").astype(str).agg(" · ".join, axis=1)
            fmt = ".1%" if indicator == "Скидка" else ".0f" if indicator == "Позиция" else ".2f"
            with alt.data_transformers.enable("default", max_rows=None):
                chart(alt.Chart(trend).mark_line(point=True).encode(
                    x=alt.X("Время МСК:T", title="Дата сбора, МСК"),
                    y=alt.Y(indicator + ":Q", axis=alt.Axis(format=fmt), scale=alt.Scale(zero=False, reverse=indicator == "Позиция")),
                    color=alt.Color("Серия:N", title=None, legend=alt.Legend(orient="bottom", columns=1)),
                    tooltip=["Товар", "Серия", alt.Tooltip("Время МСК:T", format="%d.%m.%Y %H:%M"),
                             alt.Tooltip(indicator + ":Q", format=fmt)]))
            if not trend["Серия"].duplicated().any():
                st.caption("Для построения линии требуется ещё один сопоставимый замер.")
    st.subheader("Вопросы и отзывы покупателей")
    st.caption("Накопленные тексты из доступной части страниц. Счётчики площадок могут включать другие варианты товара. "
               "В колонке «Первый сбор» указана дата обнаружения текста.")
    if texts.empty:
        if scoped_checks["Этап"].isin(["Отзывы", "Вопросы"]).any():
            st.info("Сбор текстов запускался. Подтверждённых отзывов и вопросов в выборке нет. "
                    "См. «Результаты запросов и пропуски».")
        else:
            st.info("В выборке нет отдельных проверок отзывов. Проверьте настройки сбора и доступность карточек.")
        return
    kind = st.radio("Показать тексты", ["Отзывы", "Вопросы"], index=0 if texts["Тип"].eq("Отзывы").any() else 1, horizontal=True)
    items = texts[texts["Тип"] == kind].copy()
    query = st.text_input("Найти слово в вопросах и отзывах")
    if query:
        items = items[items["Текст"].str.contains(query, case=False, regex=False, na=False)]
    tags = items.dropna(subset=["Темы"]).copy()
    if not tags.empty:
        tags["Тема"] = tags["Темы"].str.split(", ")
        totals = tags.explode("Тема").groupby(["Тема", "Площадка"]).size().rename("Текстов").reset_index()
        chart(alt.Chart(totals).mark_bar().encode(
            x=alt.X("Текстов:Q", axis=alt.Axis(tickMinStep=1)), y=alt.Y("Тема:N", sort="-x", axis=alt.Axis(labelLimit=260)),
            color="Площадка:N", tooltip=["Тема", "Площадка", "Текстов"]), height=max(140, 38*totals["Тема"].nunique()))
        if kind == "Вопросы":
            st.caption("Для рекомендаций по карточкам и FAQ сформируйте ИИ-сводку. Медицинские вопросы требуют проверки специалистом.")
    elif not items.empty:
        st.info("Для анализа тем включите API ИИ при сборе и укажите ключ OpenAI.")
    table(items[["Товар", "Площадка", "Дата", "Текст", "Темы", "Артикул", "Первый сбор", "Источник"]], row_height=90)
