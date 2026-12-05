const portraits = new Map([
    ['therapist', '/site/media/doctor-anna.webp'],
    ['surgeon', '/site/media/doctor-mark.webp'],
    ['orthodontist', '/site/media/doctor-elena.webp'],
    ['orthopaedist', '/site/media/doctor-pavel.webp'],
]);

const rubles = new Intl.NumberFormat('ru-RU', {
    style: 'currency',
    currency: 'RUB',
    maximumFractionDigits: 0,
});
const list = document.querySelector('#doctor-list');
const template = document.querySelector('#doctor-template');
const filter = document.querySelector('#doctor-filter');
const controls = document.querySelector('#doctor-controls');
const status = document.querySelector('#doctor-status');
const message = status?.querySelector('[data-doctor-message]');

function filterDoctors() {
    for (const card of list.children) {
        card.hidden = Boolean(filter.value) && card.dataset.specialty !== filter.value;
    }
}

function linkedDoctor() {
    const target = document.getElementById(location.hash.slice(1));
    return target?.parentElement === list ? target : null;
}

function changeSpecialty() {
    filterDoctors();
    if (linkedDoctor()?.hidden) history.replaceState(history.state, '', '#doctor');
}

function revealLinkedDoctor() {
    const target = linkedDoctor();
    if (!target) return;

    if (target.hidden) {
        filter.value = '';
        filterDoctors();
    }

    target.focus({preventScroll: true});
    target.scrollIntoView({block: 'start'});
}

function doctorCard(doctor, service) {
    const card = template.content.firstElementChild.cloneNode(true);
    card.id = `doctor-${doctor.service_id}`;
    card.tabIndex = -1;
    card.dataset.specialty = doctor.specialty;

    const name = card.querySelector('[data-doctor-name]');
    name.textContent = doctor.name;
    name.id = `${card.id}-name`;
    card.setAttribute('aria-labelledby', name.id);
    card.querySelector('[data-doctor-specialty]').textContent = doctor.specialty;
    card.querySelector('[data-doctor-description]').textContent = doctor.description || '';
    card.querySelector('[data-doctor-price]').textContent = rubles.format(service.price);

    const photo = card.querySelector('[data-doctor-photo]');
    const src = portraits.get(doctor.service_id);
    photo.alt = doctor.name;
    photo.loading = 'lazy';
    photo.hidden = !src;
    if (src) {
        photo.addEventListener('error', () => { photo.hidden = true; }, {once: true});
        photo.src = src;
    }

    const bookingLink = card.querySelector('[data-book-visit]');
    const parameters = new URLSearchParams({clinic: 'atlas', intent: `service:${doctor.service_id}`});
    bookingLink.href = `/cabinet?${parameters}`;
    bookingLink.dataset.bookService = doctor.service_id;
    bookingLink.setAttribute('aria-label', `Выбрать время · ${doctor.name}`);

    return card;
}

export function renderDoctors(catalog) {
    if (!list || !template || !filter || !controls || !status) return;

    const services = new Map(catalog.services.map(service => [service.id, service]));
    const doctors = Array.isArray(catalog.doctors) ? catalog.doctors : [];
    const specialties = new Set();
    const cards = [];

    for (const doctor of doctors) {
        const service = services.get(doctor?.service_id);
        if (!service?.bookable || service.price_kind !== 'fixed'
            || !Number.isSafeInteger(service.price) || service.price <= 0
            || !/^[a-z0-9][a-z0-9_-]{0,47}$/.test(doctor.service_id)
            || typeof doctor.name !== 'string' || !doctor.name.trim()
            || typeof doctor.specialty !== 'string' || !doctor.specialty.trim()) continue;

        cards.push(doctorCard(doctor, service));
        specialties.add(doctor.specialty);
    }

    const selected = filter.value;
    filter.replaceChildren(new Option('Все специальности', ''));
    for (const specialty of specialties) filter.append(new Option(specialty, specialty));
    if (specialties.has(selected)) filter.value = selected;

    list.replaceChildren(...cards);
    controls.hidden = !cards.length;
    status.hidden = Boolean(cards.length);
    if (!cards.length && message) message.textContent = 'Список врачей пока недоступен.';

    filterDoctors();
    filter.addEventListener('change', changeSpecialty);
    window.addEventListener('hashchange', revealLinkedDoctor);
    revealLinkedDoctor();
}
