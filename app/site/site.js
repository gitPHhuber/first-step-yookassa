const filters = document.querySelector('#price-filters');
const search = document.querySelector('#price-search');
const results = document.querySelector('#price-results');
const status = document.querySelector('#price-status');
const retry = document.querySelector('#price-retry');

const rubles = new Intl.NumberFormat('ru-RU');
const categories = new Map([['', 'Все услуги']]);

let services = [];
let selectedCategory = '';

function priceText(service) {
    if (service.price === 0 && service.price_kind === 'fixed') return 'Бесплатно';

    const qualifier = service.price_kind === 'from' ? 'от ' : '';
    return `${qualifier}${rubles.format(service.price)} ₽`;
}

function priceRow(service) {
    const row = document.createElement('li');
    const title = document.createElement('span');
    const price = document.createElement('span');
    title.textContent = service.name;
    price.textContent = priceText(service);
    price.className = 'price';
    row.append(title, price);
    return row;
}

function priceGroup(category, entries) {
    const group = document.createElement('section');
    const heading = document.createElement('h3');
    const list = document.createElement('ul');
    heading.textContent = category;
    list.className = 'price-list';
    list.append(...entries.map(priceRow));
    group.append(heading, list);
    return group;
}

function searchKey(value) {
    return value.toLocaleLowerCase('ru-RU').replaceAll('ё', 'е');
}

function showPrices() {
    const query = searchKey(search.value.trim());
    const groups = new Map();

    for (const service of services) {
        if (selectedCategory && service.category !== selectedCategory) continue;
        const searchable = searchKey(`${service.name} ${service.category}`);
        if (!searchable.includes(query)) continue;

        if (!groups.has(service.category)) groups.set(service.category, []);
        groups.get(service.category).push(service);
    }

    results.replaceChildren(...Array.from(groups, ([category, entries]) => priceGroup(category, entries)));
    status.textContent = groups.size ? '' : 'Услуги не найдены. Измените запрос или выберите другое направление.';
}

function makeFilters() {
    const buttons = [];

    for (const [value, label] of categories) {
        const button = document.createElement('button');
        button.type = 'button';
        button.textContent = label;
        button.setAttribute('aria-pressed', String(value === selectedCategory));
        button.addEventListener('click', () => {
            selectedCategory = value;
            filters.querySelector('[aria-pressed="true"]').setAttribute('aria-pressed', 'false');
            button.setAttribute('aria-pressed', 'true');
            showPrices();
        });
        buttons.push(button);
    }

    filters.replaceChildren(...buttons);
}

async function loadPrices() {
    status.textContent = 'Загружаем цены…';
    retry.hidden = true;
    search.disabled = true;
    results.setAttribute('aria-busy', 'true');

    try {
        const response = await fetch('/api/clinics/atlas', {headers: {'Accept': 'application/json'}});
        if (!response.ok) throw new Error(`Catalog: ${response.status}`);

        const catalog = await response.json();
        if (!Array.isArray(catalog.services)) throw new Error('Invalid catalog');

        services = catalog.services;
        for (const {category} of services) categories.set(category, category);

        search.disabled = false;
        makeFilters();
        showPrices();
    } catch {
        status.textContent = 'Прайс пока недоступен.';
        retry.hidden = false;
    } finally {
        results.setAttribute('aria-busy', 'false');
    }
}

search.addEventListener('input', showPrices);
retry.addEventListener('click', loadPrices);
loadPrices();
