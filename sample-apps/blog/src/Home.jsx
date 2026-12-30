import posts from "./posts/index.js";

export default function Home() {
  return (
    <main>
      <h1>Notes</h1>
      <ul>
        {posts.map((p) => (
          <li key={p.slug}>
            <a href={`/posts/${p.slug}`}>{p.title}</a>
          </li>
        ))}
      </ul>
    </main>
  );
}
