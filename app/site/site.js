import {directions, serviceDescriptions} from './directions.js';
import {renderDoctors} from './doctors.js';

const prices = document.querySelector('#prices');
const filters = document.querySelector('#price-filters');
const search = document.querySelector('#price-search');
const results = document.querySelector('#price-results');
const status = document.querySelector('#price-status');
const retry = document.querySelector('#price-retry');
const more = document.querySelector('#price-more');
const heading = document.querySelector('#price-heading');
const description = document.querySelector('#price-description');
const featuredCards = document.querySelectorAll('.service-card[data-price-category]');
const otherDirections = document.querySelector('#other-directions');
const directionCards = otherDirections?.querySelector('[data-other-directions]');
const directionCount = otherDirections?.querySelector('[data-other-directions-count]');
const doctorList = document.querySelector('#doctor-list');
const doctorStatus = document.querySelector('#doctor-status');
const doctorMessage = doctorStatus?.querySelector('[data-doctor-message]');

const rubles = new Intl.NumberFormat('ru-RU');
const plural = new Intl.PluralRules('ru-RU');
const serviceNouns = {one: 'услуга', few: 'услуги', many: 'услуг', other: 'услуги'};
const directionNouns = {one: 'направление', few: 'направления', many: 'направлений', other: 'направления'};
const allServices = 'Все услуги';
const pageSize = 6;

let services = [];
let categories = new Set();
let matchingServices = [];
let selectedCategory = new URLSearchParams(location.search).get('direction') ?? '';
let catalogReady = false;

function priceText(service) {
    if (service.price === 0 && service.price_kind === 'fixed') return 'Бесплатно';

    const qualifier = service.price_kind === 'from' ? 'от ' : '';
    return `${qualifier}${rubles.format(service.price)} ₽`;
}

function priceRow(service) {
    const details = serviceDescriptions.get(service.id);
    const row = document.createElement(details ? 'details' : 'div');
    const summary = document.createElement(details ? 'summary' : 'div');
    const name = document.createElement('span');
    const price = document.createElement('span');
    row.className = 'price-row';
    summary.className = 'price-row-summary';
    name.className = 'price-row-name';
    price.className = 'price-row-amount';
    name.textContent = service.name;
    price.textContent = priceText(service);
    summary.append(name, price);
    row.append(summary);

    if (details) {
        const toggle = document.createElement('span');
        const text = document.createElement('p');
        const consultation = document.createElement('a');
        toggle.className = 'price-row-toggle';
        toggle.setAttribute('aria-hidden', 'true');
        text.className = 'price-row-description';
        text.textContent = details;
        consultation.className = 'price-consult-link';
        const doctorCard = document.getElementById(`doctor-${service.id}`);
        const hasDoctor = service.bookable === true && doctorCard?.parentElement === doctorList;
        consultation.href = hasDoctor ? `#${doctorCard.id}` : '#doctor';
        consultation.textContent = hasDoctor ? 'К карточке врача' : 'Обсудить на консультации';
        summary.append(toggle);
        row.append(text, consultation);
    }

    return row;
}

function searchKey(value) {
    return value.toLocaleLowerCase('ru-RU').replaceAll('ё', 'е');
}

function appendPrices({focusNext = false} = {}) {
    const first = results.children.length;
    const rows = matchingServices.slice(first, first + pageSize).map(priceRow);
    results.append(...rows);
    more.hidden = results.children.length >= matchingServices.length;

    if (focusNext) rows[0]?.querySelector('summary')?.focus();
}

function showPrices() {
    const query = searchKey(search.value.trim());
    matchingServices = services.filter(service => {
        if (selectedCategory && service.category !== selectedCategory) return false;

        return searchKey(`${service.name} ${service.category}`).includes(query);
    });

    results.replaceChildren();
    appendPrices();
    const count = matchingServices.length;
    if (count) {
        const noun = serviceNouns[plural.select(count)];
        status.textContent = `${count} ${noun}`;
    } else {
        status.textContent = services.length
            ? 'Услуги не найдены. Измените запрос или выберите другое направление.'
            : 'В прайсе пока нет услуг.';
    }
}

function categoryUrl(category) {
    const url = new URL(location.href);
    if (category) url.searchParams.set('direction', category);
    else url.searchParams.delete('direction');
    return url;
}

function priceLinkUrl(category) {
    const url = categoryUrl(category);
    url.hash = 'prices';
    return url;
}

function selectCategory(category) {
    selectedCategory = catalogReady && !categories.has(category) ? '' : category;
    heading.textContent = selectedCategory || allServices;
    description.textContent = directions.get(selectedCategory) ?? '';
    description.hidden = !description.textContent;

    for (const button of filters.querySelectorAll('button')) {
        button.setAttribute('aria-pressed', String(button.dataset.category === selectedCategory));
    }

    const activeFilter = filters.querySelector('[aria-pressed="true"]');
    if (activeFilter && filters.scrollWidth > filters.clientWidth) {
        const strip = filters.getBoundingClientRect();
        const item = activeFilter.getBoundingClientRect();
        // Keep the selected filter in view without scrolling the page or changing focus.
        filters.scrollLeft += item.right > strip.right ? Math.ceil(item.right - strip.right)
            : item.left < strip.left ? Math.floor(item.left - strip.left) : 0;
    }

    if (catalogReady) showPrices();
}

function makeFilters() {
    const buttons = [];

    for (const category of ['', ...categories]) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'price-filter';
        button.textContent = category || allServices;
        button.dataset.category = category;
        button.addEventListener('click', () => {
            history.replaceState(history.state, '', categoryUrl(category));
            selectCategory(category);
        });
        buttons.push(button);
    }

    filters.replaceChildren(...buttons);
    selectCategory(selectedCategory);
}

function showOtherDirections() {
    if (!directionCards || !directionCount) return;

    const featuredCategories = new Set(Array.from(featuredCards, card => card.dataset.priceCategory));
    const cards = [];
    for (const category of categories) {
        if (featuredCategories.has(category)) continue;

        const card = document.createElement('a');
        const title = document.createElement('h3');
        card.className = 'direction-card';
        card.dataset.priceCategory = category;
        card.href = priceLinkUrl(category);
        title.textContent = category;
        card.append(title);
        const context = directions.get(category);
        if (context) {
            const text = document.createElement('p');
            text.textContent = context;
            card.append(text);
        }
        cards.push(card);
    }

    directionCards.replaceChildren(...cards);
    const count = cards.length;
    directionCount.textContent = `Ещё ${count} ${directionNouns[plural.select(count)]}`;
    otherDirections.hidden = count === 0;
}

function isService(service) {
    return service
        && typeof service.id === 'string'
        && typeof service.name === 'string'
        && typeof service.category === 'string'
        && Number.isSafeInteger(service.price)
        && service.price >= 0
        && ['fixed', 'from'].includes(service.price_kind);
}

function showInlinePrices() {
    const entries = new Map(services.map(service => [service.id, service]));
    for (const target of document.querySelectorAll('[data-service-price]')) {
        const service = entries.get(target.dataset.servicePrice);
        if (service) target.textContent = priceText(service);
    }
}

async function loadPrices() {
    const retryFocused = document.activeElement === retry;
    status.textContent = 'Загружаем цены…';
    retry.hidden = true;
    search.disabled = true;
    more.hidden = true;
    results.setAttribute('aria-busy', 'true');

    try {
        const response = await fetch('/api/clinics/atlas', {headers: {'Accept': 'application/json'}});
        if (!response.ok) throw new Error(`Catalog: ${response.status}`);

        const catalog = await response.json();
        if (!Array.isArray(catalog?.services) || !catalog.services.every(isService)) {
            throw new Error('Invalid catalog');
        }

        renderDoctors(catalog);
        services = catalog.services;
        categories = new Set(services.map(service => service.category));
        catalogReady = true;
        search.disabled = false;
        showInlinePrices();
        makeFilters();
        showOtherDirections();
        if (retryFocused && document.activeElement === document.body) search.focus();
    } catch {
        status.textContent = 'Прайс пока недоступен. Попробуйте загрузить его ещё раз.';
        if (doctorMessage) {
            doctorMessage.textContent = 'Не удалось загрузить список врачей. Обновите прайс, чтобы повторить.';
            doctorStatus.hidden = false;
        }
        retry.hidden = false;
        if (retryFocused && document.activeElement === document.body) retry.focus();
    } finally {
        results.setAttribute('aria-busy', 'false');
    }
}

search.addEventListener('input', showPrices);
retry.addEventListener('click', loadPrices);
more.addEventListener('click', () => appendPrices({focusNext: document.activeElement === more}));

for (const link of document.querySelectorAll('a[data-price-category]')) {
    link.href = priceLinkUrl(link.dataset.priceCategory);
}

document.addEventListener('click', event => {
    if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) {
        return;
    }
    const link = event.target.closest?.('a[data-price-category]');
    if (!link || (link.target && link.target !== '_self')) return;

    event.preventDefault();
    const category = link.dataset.priceCategory;
    const url = priceLinkUrl(category);
    if (url.href !== location.href) history.pushState(history.state, '', url);
    search.value = '';
    selectCategory(category);
    heading.tabIndex = -1;
    heading.focus({preventScroll: true});
    prices.scrollIntoView();
});

window.addEventListener('popstate', () => {
    const category = new URLSearchParams(location.search).get('direction') ?? '';
    if (category !== selectedCategory) {
        search.value = '';
        selectCategory(category);
    }
});

loadPrices();
