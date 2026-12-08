document.addEventListener("DOMContentLoaded", () => {
    // Mobile navigation
    const menuToggle = document.getElementById("menuToggle");
    const sidebar = document.getElementById("sidebar");
    if (menuToggle && sidebar) {
        menuToggle.addEventListener("click", () => {
            sidebar.classList.toggle("open");
        });
    }

    // Persist the selected colour theme between pages and browser sessions.
    const themeToggle = document.getElementById("themeToggle");
    const root = document.documentElement;

    const applyTheme = (theme) => {
        const isDark = theme === "dark";
        root.setAttribute("data-theme", isDark ? "dark" : "light");
        if (themeToggle) {
            themeToggle.setAttribute("aria-pressed", String(isDark));
            themeToggle.setAttribute(
                "aria-label",
                isDark ? "Switch to light mode" : "Switch to dark mode"
            );
            const label = themeToggle.querySelector(".theme-toggle-label");
            const icon = themeToggle.querySelector(".theme-toggle-icon");
            if (label) label.textContent = isDark ? "Light mode" : "Dark mode";
            if (icon) icon.textContent = isDark ? "☀" : "◐";
        }
    };

    let savedTheme = "light";
    try {
        savedTheme = localStorage.getItem("medislot-theme") === "dark" ? "dark" : "light";
    } catch (_) {
        // The dashboard remains usable when browser storage is unavailable.
    }
    applyTheme(savedTheme);

    if (themeToggle) {
        themeToggle.addEventListener("click", () => {
            const nextTheme = root.getAttribute("data-theme") === "dark" ? "light" : "dark";
            applyTheme(nextTheme);
            try {
                localStorage.setItem("medislot-theme", nextTheme);
            } catch (_) {
                // Theme still applies for the current page.
            }
        });
    }

    // Dismissible waitlist offer popover. The offer remains actionable in
    // the waitlist table; dismissing this notice never accepts or declines it.
    document.querySelectorAll("[data-dismiss-waitlist-offer]").forEach((button) => {
        button.addEventListener("click", () => {
            const popover = button.closest("#waitlistOfferPopover");
            if (popover) popover.remove();
        });
    });

    // Shared profile-photo preview modal.
    const modal = document.getElementById("imagePreviewModal");
    const modalImage = document.getElementById("imageModalPhoto");
    const modalCaption = document.getElementById("imageModalCaption");
    const modalOpenLink = document.getElementById("imageModalOpenLink");
    const modalClose = document.getElementById("imageModalClose");

    const closeImageModal = () => {
        if (!modal) return;
        modal.classList.remove("open");
        modal.setAttribute("aria-hidden", "true");
        if (modalImage) modalImage.removeAttribute("src");
    };

    const openImageModal = (source, expirySeconds) => {
        if (!modal || !modalImage || !source) return;
        modalImage.src = source;
        if (modalOpenLink) modalOpenLink.href = source;
        if (modalCaption) {
            const seconds = Number(expirySeconds);
            modalCaption.textContent = Number.isFinite(seconds) && seconds > 0
                ? `Temporary secure image link · expires in approximately ${Math.ceil(seconds / 60)} minute(s)`
                : "Profile photo";
        }
        modal.classList.add("open");
        modal.setAttribute("aria-hidden", "false");
        if (modalClose) modalClose.focus();
    };

    document.addEventListener("click", (event) => {
        const trigger = event.target.closest("[data-image-preview]");
        if (trigger) {
            // The dashboard avatar is inside a profile link. Stop navigation
            // when the user clicks the image itself to open its preview.
            event.preventDefault();
            event.stopPropagation();
            openImageModal(
                trigger.getAttribute("data-image-preview") || trigger.currentSrc || trigger.src,
                trigger.getAttribute("data-image-expiry")
            );
        }
    });

    document.addEventListener("keydown", (event) => {
        const trigger = event.target.closest?.("[data-image-preview]");
        if (trigger && (event.key === "Enter" || event.key === " ")) {
            event.preventDefault();
            openImageModal(
                trigger.getAttribute("data-image-preview") || trigger.currentSrc || trigger.src,
                trigger.getAttribute("data-image-expiry")
            );
        }
        if (event.key === "Escape") closeImageModal();
    });

    if (modalClose) modalClose.addEventListener("click", closeImageModal);
    if (modal) {
        modal.addEventListener("click", (event) => {
            if (event.target === modal) closeImageModal();
        });
    }

    // Show the newly selected local photo before it is uploaded.
    const photoInput = document.getElementById("profile_photo");
    const photoPreview = document.getElementById("profilePhotoPreview");
    const photoFallback = document.getElementById("profilePhotoFallback");
    const photoOpenLink = document.getElementById("profilePhotoOpenLink");
    let localPreviewUrl = null;

    if (photoInput && photoPreview) {
        photoInput.addEventListener("change", () => {
            const file = photoInput.files && photoInput.files[0];
            if (!file) return;

            const allowedTypes = ["image/jpeg", "image/png", "image/webp"];
            if (!allowedTypes.includes(file.type)) {
                window.alert("Choose a JPEG, PNG or WEBP image.");
                photoInput.value = "";
                return;
            }
            if (file.size > 5 * 1024 * 1024) {
                window.alert("The profile photo must be 5 MB or smaller.");
                photoInput.value = "";
                return;
            }

            if (localPreviewUrl) URL.revokeObjectURL(localPreviewUrl);
            localPreviewUrl = URL.createObjectURL(file);
            photoPreview.src = localPreviewUrl;
            photoPreview.setAttribute("data-image-preview", localPreviewUrl);
            photoPreview.removeAttribute("data-image-expiry");
            photoPreview.hidden = false;
            if (photoFallback) photoFallback.hidden = true;
            if (photoOpenLink) {
                photoOpenLink.href = localPreviewUrl;
                photoOpenLink.hidden = false;
                photoOpenLink.textContent = "Open selected photo ↗";
            }
        });
    }

    // Expand/collapse consultation-type table rows.
    const toggleConsultationEditor = (summaryRow) => {
        if (!summaryRow) return;
        const targetId = summaryRow.getAttribute("data-target");
        const editorRow = targetId ? document.getElementById(targetId) : null;
        if (!editorRow) return;

        const willOpen = editorRow.hidden;
        editorRow.hidden = !willOpen;
        summaryRow.setAttribute("aria-expanded", String(willOpen));
        const toggleLabel = summaryRow.querySelector("[data-consultation-label]");
        if (toggleLabel) toggleLabel.textContent = willOpen ? "Close" : "Edit";
    };

    document.addEventListener("click", (event) => {
        const closeButton = event.target.closest("[data-consultation-close]");
        if (closeButton) {
            const editorRow = closeButton.closest(".consultation-editor-row");
            const summaryRow = editorRow?.previousElementSibling;
            if (summaryRow?.matches("[data-consultation-row]")) {
                toggleConsultationEditor(summaryRow);
            }
            return;
        }

        const summaryRow = event.target.closest("[data-consultation-row]");
        if (summaryRow) {
            // Ignore text selection and links; the summary row itself is the
            // disclosure control, and its Edit button uses the same behavior.
            if (event.target.closest("a")) return;
            toggleConsultationEditor(summaryRow);
        }
    });

    document.addEventListener("keydown", (event) => {
        const summaryRow = event.target.closest?.("[data-consultation-row]");
        if (summaryRow && (event.key === "Enter" || event.key === " ")) {
            event.preventDefault();
            toggleConsultationEditor(summaryRow);
        }
    });

    // Confirm destructive actions such as disabling a consultation type.
    document.addEventListener("submit", (event) => {
        const message = event.submitter?.getAttribute("data-confirm")
            || event.target.getAttribute("data-confirm");
        if (message && !window.confirm(message)) {
            event.preventDefault();
        }
    });


    // Patient reschedule: filter the already-loaded eligible slots by their IST date.
    const reschedulePicker = document.getElementById("reschedulePicker");
    if (reschedulePicker) {
        const slotCards = Array.from(reschedulePicker.querySelectorAll(".reschedule-slot-option"));
        const fromInput = document.getElementById("rescheduleDateFrom");
        const toInput = document.getElementById("rescheduleDateTo");
        const clearDates = document.getElementById("clearRescheduleDates");
        const count = document.getElementById("rescheduleSlotCount");
        const emptyState = document.getElementById("rescheduleNoSlots");
        const selectedSummary = document.getElementById("rescheduleSelectedSlot");
        const dateValues = slotCards.map((card) => card.dataset.slotDate).filter(Boolean).sort();

        if (dateValues.length && fromInput && toInput) {
            fromInput.min = dateValues[0];
            fromInput.max = dateValues[dateValues.length - 1];
            toInput.min = dateValues[0];
            toInput.max = dateValues[dateValues.length - 1];
            // Start with the earliest available date so patients don't face a long list.
            fromInput.value = dateValues[0];
            toInput.value = dateValues[0];
        }

        const filterSlots = () => {
            const from = fromInput?.value || "";
            const to = toInput?.value || "";
            let visible = 0;
            slotCards.forEach((card) => {
                const date = card.dataset.slotDate || "";
                const show = (!from || date >= from) && (!to || date <= to);
                card.hidden = !show;
                if (show) visible += 1;
            });
            if (count) count.textContent = `${visible} of ${slotCards.length} available`;
            if (emptyState) emptyState.hidden = visible !== 0;
        };

        fromInput?.addEventListener("change", () => {
            if (toInput?.value && fromInput.value > toInput.value) toInput.value = fromInput.value;
            filterSlots();
        });
        toInput?.addEventListener("change", () => {
            if (fromInput?.value && toInput.value < fromInput.value) fromInput.value = toInput.value;
            filterSlots();
        });
        clearDates?.addEventListener("click", () => {
            if (fromInput) fromInput.value = "";
            if (toInput) toInput.value = "";
            filterSlots();
        });

        slotCards.forEach((card) => {
            const radio = card.querySelector('input[type="radio"]');
            radio?.addEventListener("change", () => {
                if (!radio.checked || !selectedSummary) return;
                const time = card.querySelector(".reschedule-slot-card strong")?.textContent?.trim() || "Selected appointment slot";
                const details = card.querySelector(".reschedule-slot-card .reschedule-slot-meta")?.textContent?.trim() || "";
                selectedSummary.textContent = `Selected: ${time}${details ? ` · ${details}` : ""}`;
                selectedSummary.classList.add("has-selection");
            });
        });
        filterSlots();
    }

    // Patient account deactivation uses an explicit, accessible confirmation dialog.
    const deactivationDialog = document.getElementById("patientDeactivationDialog");
    const openDeactivationButton = document.getElementById("openPatientDeactivation");
    const cancelDeactivationButton = document.getElementById("cancelPatientDeactivation");

    openDeactivationButton?.addEventListener("click", () => {
        if (deactivationDialog?.showModal) {
            deactivationDialog.showModal();
            cancelDeactivationButton?.focus();
        } else if (window.confirm("Deactivate your MediSlot account? Your appointment history will be retained.")) {
            const form = deactivationDialog?.querySelector("form");
            form?.requestSubmit();
        }
    });

    cancelDeactivationButton?.addEventListener("click", () => {
        deactivationDialog?.close();
        openDeactivationButton?.focus();
    });

    deactivationDialog?.addEventListener("click", (event) => {
        if (event.target === deactivationDialog) deactivationDialog.close();
    });

    // Notifications inbox: filter the existing notification cards without a page reload.
    const notificationFilters = document.querySelectorAll("[data-notification-filter]");
    const notificationItems = document.querySelectorAll("[data-notification-state]");
    const notificationNoResults = document.getElementById("notificationsNoResults");

    notificationFilters.forEach((filterButton) => {
        filterButton.addEventListener("click", () => {
            const selectedFilter = filterButton.dataset.notificationFilter || "all";
            let visibleCount = 0;

            notificationFilters.forEach((button) => {
                const isSelected = button === filterButton;
                button.classList.toggle("is-active", isSelected);
                button.setAttribute("aria-pressed", String(isSelected));
            });

            notificationItems.forEach((item) => {
                const matches = selectedFilter === "all" || item.dataset.notificationState === selectedFilter;
                item.hidden = !matches;
                if (matches) visibleCount += 1;
            });

            if (notificationNoResults) notificationNoResults.hidden = visibleCount > 0;
        });
    });

    // Patient profile: switch between read-only and edit modes.
    const patientProfileView = document.getElementById("patientProfileView");
    const patientProfileEditor = document.getElementById("patientProfileEditor");
    const editPatientProfile = document.getElementById("editPatientProfile");
    const cancelPatientProfile = document.getElementById("cancelPatientProfile");
    const patientProfileForm = document.getElementById("patientProfileForm");

    if (patientProfileView && patientProfileEditor && editPatientProfile) {
        editPatientProfile.addEventListener("click", () => {
            patientProfileView.hidden = true;
            patientProfileEditor.hidden = false;
            editPatientProfile.hidden = true;

            const firstField = patientProfileForm?.querySelector(
                "input:not([disabled]), select"
            );
            firstField?.focus();
        });

        cancelPatientProfile?.addEventListener("click", () => {
            patientProfileForm?.reset();
            patientProfileEditor.hidden = true;
            patientProfileView.hidden = false;
            editPatientProfile.hidden = false;
        });
    }
});
