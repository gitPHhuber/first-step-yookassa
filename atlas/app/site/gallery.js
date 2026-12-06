document.querySelectorAll("[data-space-gallery]").forEach((gallery) => {
    const buttons = [...gallery.querySelectorAll("[data-space-target]")];
    const photos = [...gallery.querySelectorAll("[data-space-photo]")];
    const page = gallery.querySelector(".space-page");

    if (!buttons.length || !buttons.every((button) => (
        photos.some((photo) => photo.dataset.spacePhoto === button.dataset.spaceTarget)
    ))) {
        return;
    }

    function selectPhoto(activeButton) {
        buttons.forEach((button) => {
            button.setAttribute("aria-pressed", String(button === activeButton));
        });
        photos.forEach((photo) => {
            photo.hidden = photo.dataset.spacePhoto !== activeButton.dataset.spaceTarget;
        });
        if (page) {
            const current = String(buttons.indexOf(activeButton) + 1).padStart(2, "0");
            const total = String(buttons.length).padStart(2, "0");
            page.textContent = `${current} / ${total}`;
        }
    }

    buttons.forEach((button) => {
        button.addEventListener("click", () => selectPhoto(button));
    });

    selectPhoto(buttons.find((button) => button.getAttribute("aria-pressed") === "true") ?? buttons[0]);
    gallery.classList.add("is-enhanced");
});
