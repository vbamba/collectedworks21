import React from 'react';
// CHANGED (2026-12-14): + Navigate, useParams for the Savitri line-link redirect.
import { Routes, Route, Navigate, useParams } from 'react-router-dom';
import HomePage from './pages/HomePage';
import SemanticPage from './pages/SemanticPage';
import TextSearchPage  from './pages/TextSearchPage';  // ← your new page
import ChapterPage    from './pages/ChapterPage';
import PdfViewer from './components/PdfViewer'; // Import PdfViewer component
// CHANGED: global sticky NavBar replaces the per-page <header className="page-header">
// banners (which only appeared on Search/Question pages). Provides logo,
// site title, and Search/Books/Question links — including on chapter pages
// where the user previously had no way to switch books.
import NavBar from './components/NavBar';
import './App.css';
import 'bootstrap/dist/css/bootstrap.min.css';

// NEW (2026-12-14): a shared Savitri line link /savitri/1/1/10 opens the canto's
// main address with the line highlighted: /savitri/1/1?line=10 (Flask does the
// same for crawlers and link previews).
const SavitriLineLink = () => {
    const { book, canto, line } = useParams();
    return <Navigate replace to={`/savitri/${book}/${canto}?line=${line}`} />;
};

const App = () => {
    return (
        <>
            <NavBar />
            <div className="container mt-4">
            <Routes>
                <Route path="/" element={<TextSearchPage />} />                
                <Route path="/question" element={<SemanticPage />} />  
                <Route path="/chat" element={<SemanticPage />} />                  
                <Route path="/searchtext"     element={<TextSearchPage />} />  
                <Route path="/ai"     element={<HomePage />} />                  
                <Route path="/chapter"  element={<ChapterPage />} />
                {/* CHANGED: slug-based chapter URLs were previously served only
                    by Flask's chapter.html template. Route them through the SPA
                    ChapterPage too so we have a single chapter renderer, and so
                    /read/... URLs (which nginx falls back to index.html for) no
                    longer hit the SPA shell with no matching route. */}
                <Route path="/read/:collection/:bookSlug/:slug" element={<ChapterPage />} />
                {/* NEW (2026-12-14): a Savitri canto's main address, e.g.
                    /savitri/1/1 = Book One, Canto One; and line share links. */}
                <Route path="/savitri/:book/:canto" element={<ChapterPage />} />
                <Route path="/savitri/:book/:canto/:line" element={<SavitriLineLink />} />
                <Route path="/viewer" element={<PdfViewer />} /> {/* Add the route for PdfViewer */}
            </Routes>
            </div>
        </>
    );
};

export default App;
