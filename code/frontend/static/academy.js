/* AI Academy UI; pricing and safety decisions remain authoritative on the server. */
(function () {
  "use strict";

  var children = [];
  var childrenLoaded = false;
  var recommendationTimer = 0;
  var recommendationVersion = 0;
  var manualPageSelection = false;

  function el(id) {
    return document.getElementById(id);
  }

  function t(value) {
    return window.KidBookI18n ? window.KidBookI18n.translate(value) : value;
  }

  function selected(name) {
    var input = document.querySelector('input[name="' + name + '"]:checked');
    return input ? input.value : "";
  }

  function escapeHtml(value) {
    var node = document.createElement("span");
    node.textContent = String(value || "");
    return node.innerHTML;
  }

  function csrfHeaders() {
    var token = document.querySelector('meta[name="csrf-token"]');
    return {
      "Content-Type": "application/json",
      "X-CSRF-Token": token ? token.getAttribute("content") : ""
    };
  }

  function updateOptionStyles(name) {
    document.querySelectorAll('input[name="' + name + '"]').forEach(function (input) {
      var label = input.closest("label");
      if (label) label.classList.toggle("active", input.checked);
    });
  }

  window.startAcademyExploration = function () {
    var exploration = el("academy-exploration");
    var trigger = el("academyExploreButton");
    if (!exploration) return;
    var isExpanding = exploration.hidden;
    exploration.hidden = !isExpanding;
    if (trigger) {
      trigger.setAttribute("aria-expanded", String(isExpanding));
      trigger.innerHTML = t(isExpanding ? "Hide the exploration" : "Start an exploration")
        + " <b>" + (isExpanding ? "↑" : "↓") + "</b>";
    }
    if (!isExpanding) return;
    window.requestAnimationFrame(function () {
      exploration.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  };

  function updatePrice() {
    var pages = selected("educationPageCount") || "12";
    var summaries = [el("educationPriceSummary"), el("educationPriceSummaryFooter")];

    function setPrice(value) {
      summaries.forEach(function (node) {
        if (node) node.textContent = t(value);
      });
    }

    fetch("/api/web/calc-price?page_count=" + encodeURIComponent(pages) + "&edition=electronic")
      .then(function (response) { return response.json(); })
      .then(function (data) {
        if (!data.success) throw new Error("price unavailable");
        setPrice(t("Current price:") + " $" + (Number(data.amount_cents) / 100).toFixed(2));
      })
      .catch(function () {
        setPrice("The server will confirm the price before checkout.");
      });
  }

  function updateSummary() {
    var pages = selected("educationPageCount") || "12";
    var summary = el("educationSpecSummary");
    if (summary) summary.textContent = t(pages + "-page digital educational storybook");
    updateOptionStyles("educationPageCount");
    updatePrice();
  }

  function renderChildSummary() {
    var select = el("educationChildSelect");
    var summary = el("educationChildSummary");
    if (!select || !summary) return;
    var child = children.find(function (item) {
      return String(item.id) === String(select.value);
    });
    if (!child) {
      summary.textContent = t(
        "No profile is required. The story will use “Little Explorer” without creating a fictional child profile."
      );
      return;
    }
    var profile = child.profile || {};
    var values = [
      ["Name", child.name],
      ["Age", child.age],
      ["Interests", profile.hobbies],
      ["Personality", profile.personality],
      ["Favorite animal or character", profile.favorite_animal],
      ["Recent experience", profile.recent_experience]
    ];
    summary.innerHTML = "<strong>" + escapeHtml(t("Profile details available to the story")) + "</strong><div>"
      + values.filter(function (item) { return item[1]; }).map(function (item) {
        return "<span><b>" + escapeHtml(t(item[0])) + ":</b> " + escapeHtml(item[1]) + "</span>";
      }).join("") + "</div>";
  }

  function requestRecommendation() {
    var knowledge = el("educationKnowledge").value.trim();
    var ageBand = selected("educationAgeBand");
    var note = el("educationRecommendation");
    if (!knowledge || !ageBand || !note) return;
    window.clearTimeout(recommendationTimer);
    manualPageSelection = false;
    var requestVersion = ++recommendationVersion;
    recommendationTimer = window.setTimeout(function () {
      var locale = window.KidBookI18n ? window.KidBookI18n.getLocale() : "en";
      fetch(
        "/api/web/education/recommendation?knowledge_point=" + encodeURIComponent(knowledge)
        + "&age_band=" + encodeURIComponent(ageBand)
        + "&locale=" + encodeURIComponent(locale)
      )
        .then(function (response) {
          return response.json().then(function (data) {
            if (!response.ok || !data.success) throw new Error(data.error || "Recommendation unavailable.");
            return data;
          });
        })
        .then(function (data) {
          if (requestVersion !== recommendationVersion) return;
          var pageCount = String(data.recommended_page_count || 12);
          var input = document.querySelector(
            'input[name="educationPageCount"][value="' + pageCount + '"]'
          );
          if (input && !manualPageSelection) input.checked = true;
          note.textContent = data.reason || t("We selected 12 pages as a starting point. You can still change it.");
          updateSummary();
        })
        .catch(function (error) {
          if (requestVersion !== recommendationVersion) return;
          note.textContent = t(error.message || "Recommendation unavailable. You can still choose a page count.");
        });
    }, 350);
  }

  function submit() {
    var button = el("educationSubmitBtn");
    var knowledge = el("educationKnowledge").value.trim();
    var childId = el("educationChildSelect").value;
    if (!knowledge) {
      el("educationKnowledge").focus();
      alert(t("Please enter a topic or question to explore."));
      return;
    }
    var payload = {
      book_type: "education",
      page_count: Number(selected("educationPageCount")),
      edition: "electronic",
      binding_type: "",
      education: {
        knowledge_point: knowledge,
        age_band: selected("educationAgeBand"),
        language: el("educationLanguage").value,
        uses_child_profile: !!childId
      }
    };
    if (childId) payload.child_id = childId;

    if (typeof window.showPaymentMethod === "function") {
      window.showPaymentMethod(payload, button, submitGeneration);
    } else {
      submitGeneration(payload, button);
    }
  }

  function setSubmitLabel(button, repeat) {
    button.textContent = t(repeat ? "Create another educational storybook" : "Create my educational storybook");
  }

  function submitGeneration(payload, button) {
    button.disabled = true;
    button.textContent = t("Reviewing the learning topic and creating your order...");
    fetch("/api/web/generate", {
      method: "POST",
      headers: csrfHeaders(),
      body: JSON.stringify(payload)
    })
      .then(function (response) {
        return response.json().then(function (data) {
          return { ok: response.ok, data: data };
        });
      })
      .then(function (result) {
        button.disabled = false;
        if (!result.ok || !result.data.success) {
          throw new Error(result.data.error || t("Unable to create the educational storybook."));
        }
        setSubmitLabel(button, !result.data.requires_payment);
        if (result.data.requires_payment && typeof window.openPayModal === "function") {
          window.openPayModal(result.data);
        } else if (result.data.task_id && typeof window.showProg === "function") {
          window.showProg(result.data.task_id);
        }
      })
      .catch(function (error) {
        button.disabled = false;
        setSubmitLabel(button, false);
        alert(t(error.message || "Network error. Please try again."));
      });
  }

  window.loadAcademyChildren = function () {
    var select = el("educationChildSelect");
    if (!select || childrenLoaded) return;
    select.disabled = true;
    fetch("/api/web/children")
      .then(function (response) { return response.json(); })
      .then(function (data) {
        if (!data.success) throw new Error("profiles unavailable");
        children = Array.isArray(data.children) ? data.children : [];
        childrenLoaded = true;
        select.innerHTML = '<option value="">'
          + escapeHtml(t("No profile — use “Little Explorer”"))
          + "</option>"
          + children.map(function (child) {
            return '<option value="' + escapeHtml(child.id) + '">'
              + escapeHtml(child.name || t("Unnamed child"))
              + (child.age ? " (" + escapeHtml(child.age) + ")" : "")
              + "</option>";
          }).join("");
      })
      .catch(function () {
        select.innerHTML = '<option value="">'
          + escapeHtml(t("Profiles are unavailable — continue without one"))
          + "</option>";
      })
      .finally(function () {
        select.disabled = false;
        renderChildSummary();
      });
  };

  document.addEventListener("DOMContentLoaded", function () {
    var knowledge = el("educationKnowledge");
    if (!knowledge) return;

    ["educationAgeBand", "educationPageCount"].forEach(function (name) {
      document.querySelectorAll('input[name="' + name + '"]').forEach(function (input) {
        input.addEventListener("change", function () {
          if (name === "educationAgeBand") requestRecommendation();
          if (name === "educationPageCount") manualPageSelection = true;
          updateSummary();
          updateOptionStyles(name);
        });
      });
      updateOptionStyles(name);
    });

    knowledge.addEventListener("input", requestRecommendation);
    el("educationChildSelect").addEventListener("change", renderChildSummary);
    el("educationSubmitBtn").addEventListener("click", submit);
    updateSummary();
    if (el("pg-academy").classList.contains("active")) window.loadAcademyChildren();
  });
}());
