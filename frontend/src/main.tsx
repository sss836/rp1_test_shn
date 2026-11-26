import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ShowcaseViewer } from "./pages/ShowcasePage";
import App from "./App";
import { retryRead } from "./curveRequests";
import { AuthProvider } from "./auth";
import { AppErrorBoundary } from "./components/AppErrorBoundary";
import "./styles.css";
import "./homeLayout.css";
import "./archiveLayout.css";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: { staleTime: 15_000, retry: retryRead, refetchOnWindowFocus: false }
  }
});

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <AppErrorBoundary>
        {window.location.pathname === "/showcase" ? <ShowcaseViewer/> : <AuthProvider>
          <App />
        </AuthProvider>}
      </AppErrorBoundary>
    </QueryClientProvider>
  </StrictMode>
);
