
"""Account-scoped adaptive resource suggestions using trusted provider links."""

import hashlib

import streamlit as st

from services.recommendations import (
    CATALOG,
    rank_resources,
    recommendation_context,
    resources,
)


@st.fragment(run_every=2)
def render_suggestions(repo, runtime):
    st.title("Suggestions")

    # Get personalized recommendations based on
    # profile and recorded workout history.
    context = recommendation_context(repo)

    st.write(context["headline"])

    st.caption(
        "Exercise and healthy-habit resources are educational, "
        "not medical diagnoses or individualized treatment advice."
    )

    topics = tuple(context["search_topics"])

    provider_key = hashlib.sha256(
        repr(topics).encode()
    ).hexdigest()[:16]

    statekey = f"suggestions_public_{repo.uid}_{provider_key}"
    taskkey = f"suggestions_fetch_{repo.uid}_{provider_key}"

    # Fetch resources when not already available.
    if (
        statekey not in st.session_state
        and taskkey not in runtime.tasks
    ):
        runtime.submit(
            taskkey,
            resources,
            runtime.settings,
            topics,
        )

    outcome = runtime.result(taskkey)

    if outcome is not None:
        st.session_state[statekey] = (
            outcome["value"]
            if outcome["ok"]
            else {
                "items": [
                    dict(item)
                    for item in CATALOG
                ],
                "status": ["Sources unavailable"],
                "refreshed": "",
            }
        )

    data = st.session_state.get(
        statekey,
        {
            "items": [
                dict(item)
                for item in CATALOG
            ],
            "status": [],
            "refreshed": "",
        },
    )

    # Rank resources automatically using the user's
    # profile, workout history and fitness goals.
    ranked = rank_resources(
        data["items"],
        context,
    )

    # Display all recommendations in personalized order.
    # No manual topic selection is required.
    if not ranked:
        st.info(
            "No recommendations are available right now."
        )

    columns = st.columns(2)

    for n, item in enumerate(ranked):
        with columns[n % 2], st.container(border=True):

            # Display video thumbnails when available.
            if item.get("thumbnail"):
                st.image(
                    item["thumbnail"],
                    width="stretch",
                )

            st.caption(
                item["kind"] + " · " + item["source"]
            )

            st.subheader(
                item["title"]
            )

            # Do not display the generic YouTube description.
            # Keep descriptions for other educational resources.
            if item.get("kind") != "YouTube video":
                st.write(
                    item["summary"]
                )

            # Show personalized recommendation explanation.
            st.caption(
                item["recommendation_reason"]
            )

            if item.get("published"):
                st.caption(
                    "Published: "
                    + str(item["published"])[:10]
                )

            # Open the original resource.
            st.link_button(
                "Open source",
                item["url"],
            )

            # Save a resource to the user's account.
            if st.button(
                "Save resource",
                key="bookmark_" + item["url"],
            ):
                bookmark = {
                    k: v
                    for k, v in item.items()
                    if k != "recommendation_reason"
                }

                repo.bookmark(bookmark)

                st.success("Saved.")

    # Display saved resources with removal functionality.
    with st.expander("Saved resources"):

        saved = repo.bookmarks()

        if not saved:
            st.caption(
                "Save a resource to return to it later."
            )

        for item in saved:
            url = item["url"]

            url_key = hashlib.sha256(
                url.encode("utf-8")
            ).hexdigest()[:20]

            left, right = st.columns(
                [5, 1],
                vertical_alignment="center",
            )

            with left:
                st.link_button(
                    item["title"],
                    url,
                    use_container_width=True,
                )

            with right:
                if st.button(
                    "Remove",
                    key=f"remove_saved_{repo.uid}_{url_key}",
                    use_container_width=True,
                ):
                    if repo.remove_bookmark(url):
                        st.rerun()
                    else:
                        st.warning(
                            "This resource was already removed."
                        )
